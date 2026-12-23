/*
 * osmium-roon-tap — lets the VU meters and the spectrum see what Roon plays.
 *
 * Roon Bridge (RAATServer, closed source) writes straight to the sound card
 * with snd_pcm_writei and exports nothing, so the VU daemon, which reads the
 * ring squeezelite exports in /dev/shm, had nothing to draw. This library is
 * LD_PRELOADed into roonbridge.service only: it lets every ALSA call through
 * untouched and copies the frames that were written into a ring of its own,
 * /dev/shm/osmium-roon-vis. The audio path to the DAC is not changed by one
 * bit.
 *
 * The file has the layout vu_meter_daemon.py already knows as "standard
 * 64-bit" (32-byte header, s16 ring), so the same reader serves both:
 *
 *   u32 magic  u32 version  u32 buf_size  u32 buf_index  u32 running
 *   u32 rate   u64 updated  s16 buffer[buf_size]
 *
 * buf_size and buf_index count s16 samples; the ring holds L,R pairs and
 * buf_index is the slot the next sample goes in.
 *
 * Rule: never get in the way of the audio. Whatever goes wrong here (no shm,
 * a format we do not know) turns the tap off, silently. Nothing in the write
 * path locks or allocates.
 *
 * No ALSA headers: the few prototypes are declared by hand, so this builds
 * with a bare C toolchain. The snd_pcm_format_t numbers are ALSA's ABI.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define VIS_PATH   "/dev/shm/osmium-roon-vis"
#define VIS_MAGIC  0x5054524fu  /* "ORTP" */
#define VIS_SIZE   16384u       /* s16 samples, same as squeezelite */

#define FMT_S16_LE   2
#define FMT_S24_LE   6
#define FMT_S32_LE   10
#define FMT_S24_3LE  32

struct vis {
    uint32_t magic, version, buf_size, buf_index, running, rate;
    uint64_t updated;
    int16_t  buffer[VIS_SIZE];
};

/* What was asked for a pcm before snd_pcm_hw_params commits it. */
struct pend { void *pcm; int fmt; unsigned ch, rate; };
#define NPEND 8
static struct pend pending[NPEND];
static unsigned pend_next;

/* The stream being copied. */
static void *volatile cur_pcm;
static int cur_fmt;
static unsigned cur_ch;

static struct vis *vis;
static int vis_failed;

static void *real(const char *name)
{
    static void *alsa;
    void *f = dlsym(RTLD_NEXT, name);
    if (f)
        return f;
    /* libasound came in with a dlopen()ed library: not in the global scope */
    if (!alsa)
        alsa = dlopen("libasound.so.2", RTLD_NOW | RTLD_LOCAL);
    return alsa ? dlsym(alsa, name) : NULL;
}

static struct pend *slot(void *pcm)
{
    unsigned i;
    for (i = 0; i < NPEND; i++)
        if (pending[i].pcm == pcm)
            return &pending[i];
    i = pend_next++ % NPEND;
    memset(&pending[i], 0, sizeof pending[i]);
    pending[i].pcm = pcm;
    return &pending[i];
}

static void vis_open(void)
{
    int fd;
    void *m;

    if (vis || vis_failed)
        return;
    vis_failed = 1;
    fd = open(VIS_PATH, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0644);
    if (fd < 0)
        return;
    if (fchmod(fd, 0644) || ftruncate(fd, sizeof(struct vis))) {
        close(fd);
        return;
    }
    m = mmap(NULL, sizeof(struct vis), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (m == MAP_FAILED)
        return;
    vis = m;
    vis->magic = VIS_MAGIC;
    vis->version = 1;
    vis->buf_size = VIS_SIZE;
    vis->buf_index = 0;
    vis->running = 0;
    vis_failed = 0;
}

static inline int16_t sample(const unsigned char *p, int fmt)
{
    switch (fmt) {
    case FMT_S16_LE:  return (int16_t)(p[0] | p[1] << 8);
    case FMT_S24_LE:
    case FMT_S24_3LE: return (int16_t)(p[1] | p[2] << 8);
    default:          return (int16_t)(p[2] | p[3] << 8);   /* S32_LE */
    }
}

static void copy(const void *buf, long frames)
{
    int fmt = cur_fmt;
    unsigned ch = cur_ch;
    unsigned width = fmt == FMT_S16_LE ? 2 : fmt == FMT_S24_3LE ? 3 : 4;
    unsigned right = ch > 1 ? width : 0;
    const unsigned char *p = buf;
    uint32_t i = vis->buf_index;
    long n;

    if (i >= VIS_SIZE)
        i = 0;
    i &= ~1u;
    /* more than a ringful: only the tail is worth keeping */
    if (frames > (long)(VIS_SIZE / 2)) {
        p += (size_t)(frames - VIS_SIZE / 2) * ch * width;
        frames = VIS_SIZE / 2;
    }
    for (n = 0; n < frames; n++, p += ch * width) {
        vis->buffer[i] = sample(p, fmt);
        vis->buffer[i + 1] = sample(p + right, fmt);
        i += 2;
        if (i >= VIS_SIZE)
            i = 0;
    }
    vis->buf_index = i;
    vis->updated = (uint64_t)time(NULL);
}

int snd_pcm_hw_params_set_format(void *pcm, void *params, int val)
{
    static int (*fn)(void *, void *, int);
    int r;
    if (!fn && !(fn = real("snd_pcm_hw_params_set_format")))
        return -38;
    r = fn(pcm, params, val);
    if (r >= 0)
        slot(pcm)->fmt = val;
    return r;
}

int snd_pcm_hw_params_set_channels(void *pcm, void *params, unsigned val)
{
    static int (*fn)(void *, void *, unsigned);
    int r;
    if (!fn && !(fn = real("snd_pcm_hw_params_set_channels")))
        return -38;
    r = fn(pcm, params, val);
    if (r >= 0)
        slot(pcm)->ch = val;
    return r;
}

int snd_pcm_hw_params_set_channels_last(void *pcm, void *params, unsigned *val)
{
    static int (*fn)(void *, void *, unsigned *);
    int r;
    if (!fn && !(fn = real("snd_pcm_hw_params_set_channels_last")))
        return -38;
    r = fn(pcm, params, val);
    if (r >= 0 && val)
        slot(pcm)->ch = *val;
    return r;
}

int snd_pcm_hw_params_set_rate(void *pcm, void *params, unsigned val, int dir)
{
    static int (*fn)(void *, void *, unsigned, int);
    int r;
    if (!fn && !(fn = real("snd_pcm_hw_params_set_rate")))
        return -38;
    r = fn(pcm, params, val, dir);
    if (r >= 0)
        slot(pcm)->rate = val;
    return r;
}

int snd_pcm_hw_params(void *pcm, void *params)
{
    static int (*fn)(void *, void *);
    struct pend *s;
    int r;
    if (!fn && !(fn = real("snd_pcm_hw_params")))
        return -38;
    r = fn(pcm, params);
    if (r < 0)
        return r;
    s = slot(pcm);
    cur_pcm = NULL;
    if (s->ch < 1 || s->ch > 64 || !s->rate)
        return r;
    if (s->fmt != FMT_S16_LE && s->fmt != FMT_S24_LE &&
        s->fmt != FMT_S24_3LE && s->fmt != FMT_S32_LE)
        return r;           /* native DSD and the like: no meters */
    vis_open();
    if (!vis)
        return r;
    cur_fmt = s->fmt;
    cur_ch = s->ch;
    vis->rate = s->rate;
    vis->running = 1;
    cur_pcm = pcm;
    return r;
}

long snd_pcm_writei(void *pcm, const void *buf, unsigned long size)
{
    static long (*fn)(void *, const void *, unsigned long);
    long r;
    if (!fn && !(fn = real("snd_pcm_writei")))
        return -38;
    r = fn(pcm, buf, size);
    if (r > 0 && pcm == cur_pcm && vis && buf)
        copy(buf, r);
    return r;
}

int snd_pcm_close(void *pcm)
{
    static int (*fn)(void *);
    unsigned i;
    if (!fn && !(fn = real("snd_pcm_close")))
        return -38;
    if (pcm == cur_pcm) {
        cur_pcm = NULL;
        if (vis)
            vis->running = 0;
    }
    for (i = 0; i < NPEND; i++)
        if (pending[i].pcm == pcm)
            pending[i].pcm = NULL;
    return fn(pcm);
}
