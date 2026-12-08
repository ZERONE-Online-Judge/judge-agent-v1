#define _GNU_SOURCE
#define _XOPEN_SOURCE 700
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <unistd.h>
#include <dirent.h>
#include <inttypes.h>
#include <linux/loop.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <sys/statfs.h>
#include <sys/sysmacros.h>

/* The original single-FD flush ABI below remains unchanged and silent.
 * The explicit live-shm mode follows the parent's strict identity guard and
 * reports one normal umount2 errno. Both modes keep the 15-second deadline. */
static int unmount_shm(const char *path)
{
    char resolved[PATH_MAX], output[16];
    const char *leaf, *parent;
    struct stat info;
    size_t length = strnlen(path, PATH_MAX);
    int result, number, count;

    if (!length || length >= PATH_MAX || path[0] != '/')
        return 64;
    for (size_t i = 0; i < length; i++)
        if ((unsigned char)path[i] < 32 || (unsigned char)path[i] == 127)
            return 64;
    leaf = strrchr(path, '/');
    if (leaf == path || strcmp(leaf + 1, "shm"))
        return 64;
    parent = leaf;
    while (parent > path && parent[-1] != '/')
        parent--;
    if (leaf - parent != 37 || strncmp(parent, "task-", 5))
        return 64;
    for (const char *p = parent + 5; p < leaf; p++)
        if (!((*p >= '0' && *p <= '9') || (*p >= 'a' && *p <= 'f')))
            return 64;
    if (!realpath(path, resolved) || lstat(path, &info) != 0 || !S_ISDIR(info.st_mode)
        || info.st_uid != geteuid())
        return 65;
    if (strcmp(path, resolved))
        return 64;
    /* Do not retry EINTR or EBUSY, and never use force/lazy flags. */
    errno = 0;
    result = umount2(path, 0);
    number = errno;
    if (result == 0)
        number = 0;
    else if (result != -1 || number <= 0 || number >= 4096)
        return 76;
    count = snprintf(output, sizeof(output), "%d\n", number);
    if (count <= 0 || (size_t)count >= sizeof(output)
        || write(STDOUT_FILENO, output, (size_t)count) != count)
        return 74;
    return 0;
}

#define MAX_LOOPS 1024
#define PATH_BOUND 4096
#define SYSFS_MAGIC 0x62656572
#define LOOP_QUERY_MAX_STDOUT (16 * 1024 * 1024)
_Static_assert(MAX_LOOPS * (2 * PATH_BOUND + 1024) + 4096 < LOOP_QUERY_MAX_STDOUT, "loop output bound");
_Static_assert(sizeof(struct loop_info64) == 232, "loop_info64 ABI size");
_Static_assert(offsetof(struct loop_info64, lo_device) == 0, "lo_device ABI");
_Static_assert(offsetof(struct loop_info64, lo_inode) == 8, "lo_inode ABI");
_Static_assert(offsetof(struct loop_info64, lo_rdevice) == 16, "lo_rdevice ABI");
_Static_assert(offsetof(struct loop_info64, lo_number) == 40, "lo_number ABI");
_Static_assert(offsetof(struct loop_info64, lo_file_name) == 56, "name ABI");
_Static_assert(LOOP_GET_STATUS64 == 0x4c05, "GET_STATUS64 ABI");

enum fault { OK, LIST_ERROR, OPEN_ERROR, READ_ERROR, CLOSE_ERROR, ABI_ERROR,
             CHURN, DUPLICATE, CAPACITY };
static const char *const fault_names[] = {
    "none", "list_error", "open_error", "read_error", "close_error",
    "abi_error", "churn", "duplicate", "capacity"
};
struct failure { enum fault kind; int number; };
struct target { unsigned major, minor; uint64_t inode; };
struct row {
    unsigned index, bound, sys_major, sys_minor;
    unsigned node_major, node_minor, backing_major, backing_minor;
    uint64_t node_fs, node_inode, sys_fs, sys_inode, backing_inode;
    uint64_t backing_device_wire, backing_rdevice_wire, offset, sizelimit;
    unsigned number, flags;
    size_t path_bytes;
    unsigned char path[PATH_BOUND];
};
struct operations {
    void *state;
    int (*list)(void *, unsigned *, size_t *, struct failure *);
    int (*open)(void *, unsigned, void **, struct failure *);
    int (*read)(void *, void *, struct row *, struct failure *);
    int (*close)(void *, void *, struct failure *);
};
struct result {
    struct failure error;
    unsigned sweeps, opened, closed, table_index;
    size_t count, matches;
    int consistent;
};
/* Fixed bounded memory; no table or identity cache between invocations. */
static struct row tables[2][MAX_LOOPS];

static int fail(struct failure *f, enum fault kind, int number) {
    f->kind = kind; f->number = number; return -1;
}
static int uint_value(const char *s, uint64_t maximum, uint64_t *out) {
    uint64_t value = 0;
    if (!*s) return -1;
    for (; *s; ++s) {
        if (*s < '0' || *s > '9' || value > (maximum - (unsigned)(*s-'0'))/10)
            return -1;
        value = value*10 + (unsigned)(*s-'0');
    }
    *out = value; return 0;
}
/* huge_encode_dev in Linux v6.8 is new_encode_dev, a 32-bit wire value. */
static int decode_device(uint64_t encoded, unsigned *maj, unsigned *min) {
    if (encoded > UINT32_MAX) return -1;
    *maj = (unsigned)((encoded & 0xfff00U) >> 8);
    *min = (unsigned)((encoded & 0xffU) | ((encoded >> 12) & 0xfff00U));
    return 0;
}
static int compare_index(const void *a, const void *b) {
    unsigned x=*(const unsigned *)a, y=*(const unsigned *)b;
    return (x>y)-(x<y);
}
static int matches(const struct row *r, const struct target *t) {
    return r->bound && r->backing_major==t->major && r->backing_minor==t->minor
        && r->backing_inode==t->inode;
}
static int valid_row(struct row *r, unsigned index, struct failure *f) {
    if (r->index!=index || r->bound>1 || r->node_major!=7 || r->sys_major!=7
        || r->node_minor!=r->sys_minor || !r->node_inode || !r->sys_inode)
        return fail(f, ABI_ERROR, 0);
    if (!r->bound) return 0;
    if (r->number!=index || !r->backing_inode || !r->path_bytes
        || r->path_bytes>=PATH_BOUND || memchr(r->path, 0, r->path_bytes)
        || decode_device(r->backing_device_wire,&r->backing_major,&r->backing_minor))
        return fail(f, ABI_ERROR, 0);
    unsigned ignored_major, ignored_minor;
    if (decode_device(r->backing_rdevice_wire,&ignored_major,&ignored_minor))
        return fail(f, ABI_ERROR, 0);
    return 0;
}
static int sweep(struct operations *ops, struct row *rows, struct result *r) {
    unsigned indices[MAX_LOOPS]; size_t count=0;
    if (ops->list(ops->state,indices,&count,&r->error)) return -1;
    if (count>MAX_LOOPS) return fail(&r->error,CAPACITY,0);
    qsort(indices,count,sizeof(*indices),compare_index);
    for (size_t i=0;i<count;++i) {
        if (i && indices[i]==indices[i-1]) return fail(&r->error,CHURN,0);
        void *handle=NULL;
        if (ops->open(ops->state,indices[i],&handle,&r->error)) return -1;
        ++r->opened;
        memset(&rows[i],0,sizeof(rows[i]));
        int read_result=ops->read(ops->state,handle,&rows[i],&r->error);
        struct failure close_failure={OK,0};
        int close_result=ops->close(ops->state,handle,&close_failure);
        ++r->closed;
        if (read_result) return -1;
        if (close_result) { r->error=close_failure; return -1; }
        if (valid_row(&rows[i],indices[i],&r->error)) return -1;
    }
    r->count=count; ++r->sweeps; return 0;
}
static struct result collect(struct operations *ops, const struct target *target) {
    struct result r={0};
    /* sweep clears every used row; never fault/touch all unused capacity. */
    if (sweep(ops,tables[0],&r)) return r;
    for (size_t i=0;i<r.count;++i) r.matches+=(unsigned)matches(&tables[0][i],target);
    /* Never retry away an already observed duplicate association. */
    if (r.matches>1) { r.error.kind=DUPLICATE; return r; }
    size_t first_count=r.count;
    if (sweep(ops,tables[1],&r)) return r;
    r.table_index=1; r.matches=0;
    for (size_t i=0;i<r.count;++i) r.matches+=(unsigned)matches(&tables[1][i],target);
    if (r.matches>1) { r.error.kind=DUPLICATE; return r; }
    if (r.count!=first_count || memcmp(tables[0],tables[1],first_count*sizeof(struct row))) {
        r.error.kind=CHURN; return r;
    }
    r.consistent=1; return r;
}

struct live_handle { int sysfd,nodefd; unsigned index; struct stat sys,node; };
struct live {
    int classfd,virtualfd,linksfd,devfd;
    unsigned fd_opened,fd_closed;
};
static int live_openfd(struct live *s,int base,const char *path,int flags) {
    int fd=openat(base,path,flags|O_CLOEXEC|O_NOFOLLOW);
    if (fd>=0) ++s->fd_opened;
    return fd;
}
static int live_closefd(struct live *s,int fd) {
    if (fd<0) return 0;
    int rc=close(fd); ++s->fd_closed;
    /* No retry after close(EINTR): descriptor number might already be reusable. */
    return rc;
}
static int exact_stat(const struct stat *a,const struct stat *b) {
    return a->st_dev==b->st_dev && a->st_ino==b->st_ino && a->st_rdev==b->st_rdev
        && a->st_mode==b->st_mode;
}
static int sysfs_directory(int fd) {
    struct statfs fs; struct stat info;
    return fstatfs(fd,&fs)==0 && (unsigned long)fs.f_type==SYSFS_MAGIC
        && fstat(fd,&info)==0 && S_ISDIR(info.st_mode) && info.st_uid==0;
}
static int read_at(struct live *s,int base,const char *name,unsigned char *out,size_t bound,size_t *length) {
    int fd=live_openfd(s,base,name,O_RDONLY); if (fd<0) return -1;
    struct stat info; int saved=0; size_t used=0;
    if (fstat(fd,&info) || !S_ISREG(info.st_mode) || info.st_uid!=0) saved=errno ? errno : EINVAL;
    while (!saved && used<bound) {
        ssize_t n=read(fd,out+used,bound-used);
        if (n<0) saved=errno; else if (!n) break; else used+=(size_t)n;
    }
    if (!saved && used==bound) saved=EOVERFLOW;
    if (live_closefd(s,fd) && !saved) saved=errno;
    if (saved) { errno=saved; return -1; }
    *length=used; return 0;
}
static int sysdev(struct live *s,int sysfd,unsigned *maj,unsigned *min) {
    unsigned char bytes[64]; size_t n;
    if (read_at(s,sysfd,"dev",bytes,sizeof(bytes),&n)) return -1;
    if (n<4 || bytes[n-1]!='\n') { errno=EINVAL; return -1; }
    bytes[n-1]=0; char *colon=strchr((char *)bytes,':'); uint64_t a,b;
    if (!colon) { errno=EINVAL; return -1; }
    *colon=0;
    if (uint_value((char *)bytes,4095,&a) || uint_value(colon+1,1048575,&b)) { errno=EINVAL; return -1; }
    *maj=(unsigned)a; *min=(unsigned)b; return 0;
}
static int symlink_identity(struct live *s,unsigned index,unsigned maj,unsigned min) {
    char name[64],expected[128],link[256];
    snprintf(name,sizeof(name),"%u:%u",maj,min);
    snprintf(expected,sizeof(expected),"../../devices/virtual/block/loop%u",index);
    ssize_t n=readlinkat(s->linksfd,name,link,sizeof(link));
    if (n<0) return -1;
    if ((size_t)n!=strlen(expected) || memcmp(link,expected,(size_t)n)) { errno=EINVAL; return -1; }
    return 0;
}
static int live_list(void *state,unsigned *items,size_t *count,struct failure *f) {
    struct live *s=state; *count=0;
    int fd=live_openfd(s,s->classfd,".",O_RDONLY|O_DIRECTORY);
    if (fd<0) return fail(f,LIST_ERROR,errno);
    DIR *directory=fdopendir(fd);
    if (!directory) { int saved=errno; live_closefd(s,fd); return fail(f,LIST_ERROR,saved); }
    struct dirent *entry; int saved=0;
    for (;;) {
        errno=0; entry=readdir(directory); if (!entry) { saved=errno; break; }
        if (strncmp(entry->d_name,"loop",4)) continue;
        const char *digits=entry->d_name+4; uint64_t value;
        if (!*digits || strspn(digits,"0123456789")!=strlen(digits)) continue; /* Exclude partitions. */
        if (uint_value(digits,UINT_MAX,&value)) { saved=EOVERFLOW; break; }
        if (*count==MAX_LOOPS) { saved=EOVERFLOW; break; }
        items[(*count)++]=(unsigned)value;
    }
    if (closedir(directory) && !saved) saved=errno;
    ++s->fd_closed;
    return saved ? fail(f,LIST_ERROR,saved) : 0;
}
static int live_open(void *state,unsigned index,void **handle,struct failure *f) {
    struct live *s=state; struct live_handle *h=calloc(1,sizeof(*h));
    if (!h) return fail(f,OPEN_ERROR,ENOMEM);
    h->sysfd=h->nodefd=-1; h->index=index; char name[64];
    snprintf(name,sizeof(name),"loop%u",index);
    h->sysfd=live_openfd(s,s->virtualfd,name,O_RDONLY|O_DIRECTORY);
    if (h->sysfd>=0) h->nodefd=live_openfd(s,s->devfd,name,O_RDONLY|O_NONBLOCK);
    int saved=0;
    if (h->sysfd<0 || h->nodefd<0) saved=errno;
    else if (!sysfs_directory(h->sysfd) || fstat(h->sysfd,&h->sys) || fstat(h->nodefd,&h->node)) saved=errno ? errno : EINVAL;
    else if (!S_ISBLK(h->node.st_mode) || major(h->node.st_rdev)!=7) saved=EINVAL;
    if (saved) { live_closefd(s,h->nodefd); live_closefd(s,h->sysfd); free(h); return fail(f,OPEN_ERROR,saved); }
    *handle=h; return 0;
}
static int live_read(void *state,void *handle,struct row *r,struct failure *f) {
    struct live *s=state; struct live_handle *h=handle;
    struct loop_info64 first,second; memset(&first,0,sizeof(first)); memset(&second,0,sizeof(second));
    unsigned maj,min,after_major,after_minor; struct stat sys_after,node_after,node_path,sys_path;
    char name[64]; snprintf(name,sizeof(name),"loop%u",h->index);
    if (sysdev(s,h->sysfd,&maj,&min) || maj!=7 || major(h->node.st_rdev)!=maj
        || minor(h->node.st_rdev)!=min || symlink_identity(s,h->index,maj,min)) return fail(f,READ_ERROR,errno ? errno : EINVAL);
    int a=ioctl(h->nodefd,LOOP_GET_STATUS64,&first), a_errno=a ? errno : 0;
    if (a && a_errno!=ENXIO) return fail(f,READ_ERROR,a_errno);
    int loopfd=live_openfd(s,h->sysfd,"loop",O_RDONLY|O_DIRECTORY), path_errno=0;
    int loop_directory_absent=loopfd<0 && errno==ENOENT;
    size_t length=0; unsigned char path[PATH_BOUND+1];
    if (loopfd<0) path_errno=errno;
    else {
        if (!sysfs_directory(loopfd) || read_at(s,loopfd,"backing_file",path,sizeof(path),&length)) path_errno=errno ? errno : EINVAL;
        if (live_closefd(s,loopfd)) return fail(f,CLOSE_ERROR,errno);
    }
    int b=ioctl(h->nodefd,LOOP_GET_STATUS64,&second), b_errno=b ? errno : 0;
    if (b && b_errno!=ENXIO) return fail(f,READ_ERROR,b_errno);
    if (a!=b || (a && a_errno!=b_errno)) return fail(f,CHURN,0);
    if (!a && (path_errno || !length || length>PATH_BOUND || path[length-1]!='\n'
                || memcmp(&first,&second,sizeof(first)))) return fail(f,path_errno ? READ_ERROR : CHURN,path_errno);
    if (a && !loop_directory_absent) return fail(f,CHURN,path_errno);
    if (fstat(h->sysfd,&sys_after) || fstat(h->nodefd,&node_after)
        || fstatat(s->devfd,name,&node_path,AT_SYMLINK_NOFOLLOW)
        || fstatat(s->virtualfd,name,&sys_path,AT_SYMLINK_NOFOLLOW)
        || sysdev(s,h->sysfd,&after_major,&after_minor) || symlink_identity(s,h->index,maj,min)) return fail(f,READ_ERROR,errno);
    if (!exact_stat(&h->sys,&sys_after) || !exact_stat(&h->sys,&sys_path)
        || !exact_stat(&h->node,&node_after) || !exact_stat(&h->node,&node_path)
        || after_major!=maj || after_minor!=min) return fail(f,CHURN,0);
    r->index=h->index; r->bound=(unsigned)!a; r->sys_major=maj; r->sys_minor=min;
    r->node_major=major(h->node.st_rdev); r->node_minor=minor(h->node.st_rdev);
    r->node_fs=h->node.st_dev; r->node_inode=h->node.st_ino; r->sys_fs=h->sys.st_dev; r->sys_inode=h->sys.st_ino;
    if (!a) {
        r->number=first.lo_number; r->backing_device_wire=first.lo_device;
        r->backing_rdevice_wire=first.lo_rdevice; r->backing_inode=first.lo_inode;
        r->offset=first.lo_offset; r->sizelimit=first.lo_sizelimit; r->flags=first.lo_flags;
        r->path_bytes=length-1; memcpy(r->path,path,r->path_bytes);
        /* lo_file_name is deliberately not used as a full backing path. */
    }
    return 0;
}
static int live_close(void *state,void *handle,struct failure *f) {
    struct live *s=state; struct live_handle *h=handle; int saved=0;
    if (live_closefd(s,h->nodefd)) saved=errno;
    if (live_closefd(s,h->sysfd) && !saved) saved=errno;
    free(h); return saved ? fail(f,CLOSE_ERROR,saved) : 0;
}
static int live_init(struct live *s,struct failure *f) {
    s->classfd=s->virtualfd=s->linksfd=s->devfd=-1;
    s->classfd=live_openfd(s,AT_FDCWD,"/sys/class/block",O_RDONLY|O_DIRECTORY);
    s->virtualfd=live_openfd(s,AT_FDCWD,"/sys/devices/virtual/block",O_RDONLY|O_DIRECTORY);
    s->linksfd=live_openfd(s,AT_FDCWD,"/sys/dev/block",O_RDONLY|O_DIRECTORY);
    s->devfd=live_openfd(s,AT_FDCWD,"/dev",O_RDONLY|O_DIRECTORY);
    if (s->classfd<0 || s->virtualfd<0 || s->linksfd<0 || s->devfd<0
        || !sysfs_directory(s->classfd) || !sysfs_directory(s->virtualfd) || !sysfs_directory(s->linksfd))
        return fail(f,OPEN_ERROR,errno ? errno : EINVAL);
    return 0;
}
static int live_shutdown(struct live *s,struct failure *f) {
    int saved=0; int fds[]={s->devfd,s->linksfd,s->virtualfd,s->classfd};
    for (size_t i=0;i<sizeof(fds)/sizeof(fds[0]);++i) if (live_closefd(s,fds[i]) && !saved) saved=errno;
    return saved ? fail(f,CLOSE_ERROR,saved) : 0;
}
static void print_result(const struct result *r,const struct target *t,unsigned backend_refs) {
    printf("{\"schema\":\"zoj-taskfs-loop-query/v1\",\"state\":\"%s\",\"error\":\"%s\",\"errno\":%d,"
           "\"sweeps\":%u,\"inventory_count\":%zu,\"handles_opened\":%u,\"handles_closed\":%u,"
           "\"backend_refs\":%u,\"inventory_consistent\":%s,\"matches\":[",
           r->error.kind==OK ? "OBSERVED" : "REJECTED",fault_names[r->error.kind],r->error.number,
           r->sweeps,r->count,r->opened,r->closed,backend_refs,r->consistent ? "true" : "false");
    int comma=0;
    for (size_t i=0;i<r->count && i<MAX_LOOPS;++i) {
        const struct row *row=&tables[r->table_index][i]; if (!matches(row,t)) continue;
        printf("%s{\"name\":\"/dev/loop%u\",\"loop_major\":%u,\"loop_minor\":%u,\"lo_number\":%u,"
               "\"back_major\":%u,\"back_minor\":%u,\"back_inode\":%"PRIu64",\"offset\":%"PRIu64","
               "\"sizelimit\":%"PRIu64",\"flags\":%u,\"node_fs\":%"PRIu64",\"node_inode\":%"PRIu64","
               "\"sys_fs\":%"PRIu64",\"sys_inode\":%"PRIu64",\"backing_file_hex\":\"",
               comma++ ? "," : "",row->index,row->node_major,row->node_minor,row->number,
               row->backing_major,row->backing_minor,row->backing_inode,row->offset,row->sizelimit,row->flags,
               row->node_fs,row->node_inode,row->sys_fs,row->sys_inode);
        for (size_t j=0;j<row->path_bytes;++j) printf("%02x",row->path[j]);
        printf("\"}");
    }
    printf("]}\n");
}
static int loop_associations(const char *major_text, const char *minor_text, const char *inode_text)
{
    uint64_t maj,min,ino;
    if (uint_value(major_text,4095,&maj) || uint_value(minor_text,1048575,&min)
        || uint_value(inode_text,UINT64_MAX,&ino) || !ino) return 64;
    struct target target={(unsigned)maj,(unsigned)min,ino}; struct live state={0};
    struct operations ops={&state,live_list,live_open,live_read,live_close}; struct result r={0};
    if (!live_init(&state,&r.error)) r=collect(&ops,&target);
    struct failure close_failure={0};
    if (live_shutdown(&state,&close_failure) && r.error.kind==OK) r.error=close_failure;
    if (state.fd_opened!=state.fd_closed) r.error.kind=CLOSE_ERROR;
    print_result(&r,&target,state.fd_opened-state.fd_closed);
    if (ferror(stdout) || fflush(stdout)) return 74;
    return r.error.kind==OK ? 0 : 2;
}

int main(int argc, char **argv)
{
    char *end;
    long number;
    struct stat info;
    int result;

    if (argc == 5 && !strcmp(argv[1], "--loop-associations"))
        return loop_associations(argv[2], argv[3], argv[4]);
    if (argc == 3 && !strcmp(argv[1], "--umount-shm"))
        return unmount_shm(argv[2]);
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
