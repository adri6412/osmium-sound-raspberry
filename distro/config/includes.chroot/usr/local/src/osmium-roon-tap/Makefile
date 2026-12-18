# osmium-roon-tap — copies what Roon Bridge plays into /dev/shm for the VU
# daemon (LD_PRELOAD, see roon-tap.c). Built at image time by
# distro/config/hooks/normal/0436-osmium-roon-tap.hook.chroot.

CC      ?= cc
CFLAGS  ?= -O2 -Wall -Wextra
CFLAGS  += -fPIC -fvisibility=default

libroon-tap.so: roon-tap.c
	$(CC) $(CFLAGS) -shared -o $@ $< -ldl

clean:
	rm -f libroon-tap.so

.PHONY: clean
