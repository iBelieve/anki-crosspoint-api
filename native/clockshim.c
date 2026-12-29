// Shifts the wall clock of the process that preloads this library.
//
// Anki's scheduler reads the current time itself, so replaying an answer as of
// the time it was given needs the clock to say that time.

#define _GNU_SOURCE
#include <stdatomic.h>
#include <stdint.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#define NS_PER_SEC 1000000000LL

static _Atomic int64_t offset_ns;

void clockshim_set_offset(int64_t ns) { atomic_store(&offset_ns, ns); }

int clock_gettime(clockid_t clock, struct timespec *out) {
  const int result = (int)syscall(SYS_clock_gettime, clock, out);
  if (result != 0 || clock != CLOCK_REALTIME) return result;
  const int64_t now = (int64_t)out->tv_sec * NS_PER_SEC + out->tv_nsec + atomic_load(&offset_ns);
  out->tv_sec = now / NS_PER_SEC;
  out->tv_nsec = now % NS_PER_SEC;
  return 0;
}
