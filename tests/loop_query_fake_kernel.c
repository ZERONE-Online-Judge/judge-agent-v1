/* Compile-only interception: every syscall reachable in live_read is fake. */
#define openat fake_openat
#define close fake_closefd
#define fstat fake_fstat
#define fstatat fake_fstatat
#define fstatfs fake_fstatfs
#define read fake_readfd
#define readlinkat fake_readlinkat
#define ioctl fake_ioctl
#define fdopendir fake_fdopendir
#define readdir fake_readdir
#define closedir fake_closedir
#define main prototype_main
#include "../app/taskfs_flush.c"
#undef main
#include <stdarg.h>

static uint64_t encode_device(unsigned maj,unsigned min) {
 return (uint64_t)((min & 0xffU) | (maj << 8) | ((min & ~0xffU) << 12));
}

enum kind { K_NONE, K_CLASS, K_VIRTUAL, K_LINKS, K_DEV, K_SYS, K_NODE, K_DEVFILE, K_LOOPDIR, K_BACKFILE, K_CURSOR };
struct descriptor { enum kind kind; int active; size_t position; };
static struct descriptor descriptors[256];
static const char *scenario;
static unsigned allocated=10,total_opened,total_closed,ioctls;

static int mock_error(int number) { errno=number; return -1; }
static int allocate(enum kind kind) {
    if (allocated==256) return mock_error(EMFILE);
    unsigned n=allocated++; descriptors[n]=(struct descriptor){kind,1,0}; ++total_opened; return (int)n;
}
static enum kind descriptor_kind(int fd) {
    return fd>=0 && fd<256 && descriptors[fd].active ? descriptors[fd].kind : K_NONE;
}
int fake_openat(int base,const char *path,int flags,...) {
    if ((flags & O_ACCMODE)!=O_RDONLY || !(flags & O_NOFOLLOW) || !(flags & O_CLOEXEC)) return mock_error(EPERM);
    if (base==AT_FDCWD) {
        if (!strcmp(path,"/sys/class/block")) return allocate(K_CLASS);
        if (!strcmp(path,"/sys/devices/virtual/block")) return allocate(K_VIRTUAL);
        if (!strcmp(path,"/sys/dev/block")) return allocate(K_LINKS);
        if (!strcmp(path,"/dev")) return allocate(K_DEV);
        return mock_error(ENOENT);
    }
    enum kind kind=descriptor_kind(base);
    if (kind==K_CLASS && !strcmp(path,".")) return allocate(K_CURSOR);
    if (kind==K_VIRTUAL && !strcmp(path,"loop2")) return allocate(K_SYS);
    if (kind==K_DEV && !strcmp(path,"loop2")) {
        if (!strcmp(scenario,"node_permission")) return mock_error(EACCES);
        if (!strcmp(scenario,"node_absent")) return mock_error(ENOENT);
        return allocate(K_NODE);
    }
    if (kind==K_SYS && !strcmp(path,"dev")) return allocate(K_DEVFILE);
    if (kind==K_SYS && !strcmp(path,"loop")) {
        if (!strcmp(scenario,"unbound") || !strcmp(scenario,"backing_absent")) return mock_error(ENOENT);
        return allocate(K_LOOPDIR);
    }
    if (kind==K_LOOPDIR && !strcmp(path,"backing_file")) {
        if (!strcmp(scenario,"backing_permission")) return mock_error(EACCES);
        if (!strcmp(scenario,"enxio_backing_enoent")
            || !strcmp(scenario,"enxio_backing_enoent_close_eintr")) return mock_error(ENOENT);
        return allocate(K_BACKFILE);
    }
    return mock_error(ENOENT);
}
int fake_closefd(int fd) {
    enum kind kind=descriptor_kind(fd);
    if (kind==K_NONE) return mock_error(EBADF);
    descriptors[fd].active=0; ++total_closed;
    if ((!strcmp(scenario,"node_close_eintr") && kind==K_NODE)
        || (!strcmp(scenario,"closedir_eintr") && kind==K_CURSOR)
        || (!strcmp(scenario,"enxio_backing_enoent_close_eintr") && kind==K_LOOPDIR)
        || (!strcmp(scenario,"loop_close_eintr") && kind==K_LOOPDIR)) return mock_error(EINTR);
    return 0;
}
struct mock_directory { int fd; unsigned position; struct dirent entry; };
DIR *fake_fdopendir(int fd) {
    if (descriptor_kind(fd)!=K_CURSOR) { errno=EBADF; return NULL; }
    if (!strcmp(scenario,"fdopendir_error")) { errno=ENOMEM; return NULL; }
    struct mock_directory *directory=calloc(1,sizeof(*directory));
    if (!directory) return NULL;
    directory->fd=fd; return (DIR *)directory;
}
struct dirent *fake_readdir(DIR *opaque) {
    struct mock_directory *directory=(struct mock_directory *)opaque;
    if (!strcmp(scenario,"readdir_eio")) { errno=EIO; return NULL; }
    if (!strcmp(scenario,"list_capacity")) {
        if (directory->position==MAX_LOOPS+1) { errno=0; return NULL; }
        snprintf(directory->entry.d_name,sizeof(directory->entry.d_name),"loop%u",directory->position++);
        return &directory->entry;
    }
    const char *names[]={".","..","sda","loop2p1","loop-invalid","loop2"};
    unsigned count=(unsigned)(sizeof(names)/sizeof(names[0]));
    if (!strcmp(scenario,"list_duplicate") && directory->position==count) {
        ++directory->position;strcpy(directory->entry.d_name,"loop2");return &directory->entry;
    }
    if (directory->position>=count) { errno=0; return NULL; }
    strcpy(directory->entry.d_name,names[directory->position++]);return &directory->entry;
}
int fake_closedir(DIR *opaque) {
    struct mock_directory *directory=(struct mock_directory *)opaque;
    int fd=directory->fd;free(directory);return fake_closefd(fd);
}
static void info_for_kind(enum kind kind,struct stat *out) {
    memset(out,0,sizeof(*out));out->st_uid=0;out->st_dev=makedev(0,5);out->st_nlink=1;
    if (kind==K_NODE) { out->st_mode=S_IFBLK|0600;out->st_ino=42;out->st_rdev=makedev(7,2); }
    else if (kind==K_DEVFILE || kind==K_BACKFILE) { out->st_mode=S_IFREG|0444;out->st_ino=44; }
    else { out->st_mode=S_IFDIR|0555;out->st_ino=43; }
}
int fake_fstat(int fd,struct stat *out) {
    enum kind kind=descriptor_kind(fd); if (!kind) return mock_error(EBADF);
    info_for_kind(kind,out); return 0;
}
int fake_fstatat(int base,const char *path,struct stat *out,int flags) {
    if (flags!=AT_SYMLINK_NOFOLLOW || strcmp(path,"loop2")) return mock_error(EINVAL);
    enum kind kind=descriptor_kind(base);
    if (kind==K_DEV) {
        info_for_kind(K_NODE,out); if (!strcmp(scenario,"node_swap")) ++out->st_ino; return 0;
    }
    if (kind==K_VIRTUAL) {
        info_for_kind(K_SYS,out); if (!strcmp(scenario,"sysfs_swap")) ++out->st_ino; return 0;
    }
    return mock_error(ENOENT);
}
int fake_fstatfs(int fd,struct statfs *out) {
    if (!descriptor_kind(fd)) return mock_error(EBADF);
    memset(out,0,sizeof(*out));out->f_type=!strcmp(scenario,"not_sysfs") ? 0x1234 : SYSFS_MAGIC; return 0;
}
ssize_t fake_readfd(int fd,void *out,size_t count) {
    enum kind kind=descriptor_kind(fd); if (!kind) return mock_error(EBADF);
    if (!strcmp(scenario,"read_eio")) return mock_error(EIO);
    char bytes[PATH_BOUND+32]; size_t length;
    if (kind==K_DEVFILE) {
        const char *text=!strcmp(scenario,"sysdev_mismatch") ? "7:3\n" : "7:2\n";
        strcpy(bytes,text); length=strlen(text);
    } else if (kind==K_BACKFILE) {
        const char *text="/private/task-0123456789abcdef0123456789abcdef/backing.ext4\n";
        strcpy(bytes,text); length=strlen(text);
        if (!strcmp(scenario,"truncated_path")) { memset(bytes,'x',sizeof(bytes));length=sizeof(bytes); }
        if (!strcmp(scenario,"no_path_newline")) --length;
    } else return mock_error(EINVAL);
    size_t position=descriptors[fd].position;
    if (position>=length) return 0;
    size_t n=length-position; if (n>count) n=count;
    memcpy(out,bytes+position,n);descriptors[fd].position+=n;return (ssize_t)n;
}
ssize_t fake_readlinkat(int base,const char *path,char *out,size_t count) {
    if (descriptor_kind(base)!=K_LINKS || strcmp(path,"7:2")) return mock_error(ENOENT);
    const char *value=!strcmp(scenario,"link_swap") ? "../../devices/virtual/block/loop9" : "../../devices/virtual/block/loop2";
    size_t n=strlen(value);if (n>count) n=count;memcpy(out,value,n);return (ssize_t)n;
}
int fake_ioctl(int fd,unsigned long request,...) {
    if (descriptor_kind(fd)!=K_NODE || request!=LOOP_GET_STATUS64) return mock_error(EINVAL);
    ++ioctls;
    if (!strcmp(scenario,"ioctl_eio")) return mock_error(EIO);
    if (!strcmp(scenario,"ioctl_eperm")) return mock_error(EPERM);
    if (!strcmp(scenario,"ioctl_efault")) return mock_error(EFAULT);
    if (!strcmp(scenario,"ioctl_eintr") && ioctls==2) return mock_error(EINTR);
    if (!strcmp(scenario,"unbound") || !strcmp(scenario,"enxio_with_path")
        || !strcmp(scenario,"enxio_backing_enoent")
        || !strcmp(scenario,"enxio_backing_enoent_close_eintr")) return mock_error(ENXIO);
    if (!strcmp(scenario,"enxio_then_bound") && ioctls==1) return mock_error(ENXIO);
    va_list arguments;va_start(arguments,request);struct loop_info64 *out=va_arg(arguments,struct loop_info64 *);va_end(arguments);
    memset(out,0,sizeof(*out));out->lo_device=encode_device(253,2);out->lo_inode=777;out->lo_number=2;
    /* Deliberately forged/truncated configured label; actual full path is sysfs. */
    memset(out->lo_file_name,'z',LO_NAME_SIZE);
    if (!strcmp(scenario,"status_rebind") && ioctls==2) out->lo_inode=888;
    if (!strcmp(scenario,"wire_overflow")) out->lo_device=UINT64_C(1)<<60;
    if (!strcmp(scenario,"wrong_lo_number")) out->lo_number=9;
    return 0;
}
int main(int argc,char **argv) {
    if (argc!=2) return 2;
    scenario=argv[1];
    char *arguments[]={"trusted-helper","--loop-associations","253","2","777",NULL};
    int result=prototype_main(5,arguments);
    if (total_opened!=total_closed) return 3;
    for (size_t i=0;i<256;++i) if (descriptors[i].active) return 3;
    return result;
}
