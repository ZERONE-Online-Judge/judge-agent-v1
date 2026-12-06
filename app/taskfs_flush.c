#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

/* Trusted child contract: one inherited regular-file descriptor, no paths,
 * output, privilege changes or filesystem selection. The supervisor retains
 * the verified inode and enforces the original 15-second child deadline. */
int main(int argc, char **argv)
{
    char *end;
    long number;
    struct stat info;
    int result;

    if (argc != 2 || argv[1][0] < '0' || argv[1][0] > '9')
        return 64;
    errno = 0;
    number = strtol(argv[1], &end, 10);
    if (errno != 0 || *end != '\0' || number < 3 || number > INT_MAX)
        return 64;
    if (fstat((int)number, &info) != 0 || !S_ISREG(info.st_mode))
        return 65;

    do {
        result = fsync((int)number);
    } while (result == -1 && errno == EINTR);
    if (result != 0)
        return 70;
    if (posix_fadvise((int)number, 0, 0, POSIX_FADV_DONTNEED) != 0)
        return 71;
    return 0;
}
