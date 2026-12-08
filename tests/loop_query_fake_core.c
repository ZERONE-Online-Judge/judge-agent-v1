#define main trusted_helper_main
#include "../app/taskfs_flush.c"
#undef main
static uint64_t encode_device(unsigned maj,unsigned min) {
 return (uint64_t)((min & 0xffU) | (maj << 8) | ((min & ~0xffU) << 12));
}
/* Synthetic backend exercises collection/refcounts without /dev or /sys reads. */
struct fake {
    const char *scenario; unsigned lists, reads, refs, next_index;
    unsigned total_opened,total_closed;
};
static int fake_list(void *state,unsigned *items,size_t *count,struct failure *f) {
    struct fake *s=state; ++s->lists;
    if (!strcmp(s->scenario,"list_error")) return fail(f,LIST_ERROR,EACCES);
    if (!strcmp(s->scenario,"capacity")) { *count=MAX_LOOPS+1; return 0; }
    items[0]=2; items[1]=9; *count=2;
    if (!strcmp(s->scenario,"churn") && s->lists==2) items[1]=10;
    if (!strcmp(s->scenario,"list_duplicate")) items[1]=2;
    return 0;
}
static int fake_open(void *state,unsigned index,void **handle,struct failure *f) {
    struct fake *s=state;
    if (!strcmp(s->scenario,"permission")) return fail(f,OPEN_ERROR,EACCES);
    if (s->refs) return fail(f,OPEN_ERROR,EBUSY);
    s->next_index=index; ++s->refs; ++s->total_opened; *handle=s; return 0;
}
static int fake_read(void *state,void *handle,struct row *r,struct failure *f) {
    struct fake *s=state;
    if (handle!=s || s->refs!=1) return fail(f,READ_ERROR,EBADF);
    ++s->reads;
    if (!strcmp(s->scenario,"ioctl_error")) return fail(f,READ_ERROR,EIO);
    if (!strcmp(s->scenario,"missing_node")) return fail(f,READ_ERROR,ENOENT);
    if (!strcmp(s->scenario,"ioctl_eintr")) return fail(f,READ_ERROR,EINTR);
    if (!strcmp(s->scenario,"ioctl_enodev")) return fail(f,READ_ERROR,ENODEV);
    if (!strcmp(s->scenario,"truncated_path")) return fail(f,READ_ERROR,EOVERFLOW);
    r->index=s->next_index; r->number=r->index;
    r->node_major=r->sys_major=7; r->node_minor=r->sys_minor=r->index;
    r->node_fs=5; r->node_inode=100+r->index; r->sys_fs=6; r->sys_inode=200+r->index;
    r->bound=strcmp(s->scenario,"unbound")!=0;
    if (!r->bound) return 0;
    r->backing_device_wire=encode_device(253,2); r->backing_rdevice_wire=0;
    r->backing_inode=r->index==2 ? 777 : 999;
    if (!strcmp(s->scenario,"duplicate") || !strcmp(s->scenario,"duplicate_alias")
        || !strcmp(s->scenario,"duplicate_offset")
        || (!strcmp(s->scenario,"duplicate_second") && s->lists==2)) r->backing_inode=777;
    if (!strcmp(s->scenario,"duplicate_offset") && r->index==9) r->offset=512;
    if (!strcmp(s->scenario,"absent")) r->backing_inode=999;
    if (!strcmp(s->scenario,"rebind") && s->lists==2 && r->index==2) r->backing_inode=888;
    if (!strcmp(s->scenario,"node_swap") && s->lists==2) ++r->node_inode;
    if (!strcmp(s->scenario,"sysfs_swap") && s->lists==2) ++r->sys_inode;
    if (!strcmp(s->scenario,"wrong_number")) ++r->number;
    if (!strcmp(s->scenario,"bad_wire")) r->backing_device_wire=UINT64_C(1)<<60;
    if (!strcmp(s->scenario,"rdev_swap") && s->lists==2) ++r->node_minor;
    if (!strcmp(s->scenario,"offset_churn") && s->lists==2) r->offset=512;
    if (!strcmp(s->scenario,"flags_churn") && s->lists==2) r->flags=LO_FLAGS_AUTOCLEAR;
    const char *path="/private/task-0123456789abcdef0123456789abcdef/backing.ext4";
    if (!strcmp(s->scenario,"duplicate_alias") && r->index==9)
        path="/old namespace/task-0123456789abcdef0123456789abcdef/backing.ext4";
    if (!strcmp(s->scenario,"wrong_path")) path="/private/task-fedcba9876543210fedcba9876543210/backing.ext4";
    if (!strcmp(s->scenario,"path_space")) path="/old root/task-0123456789abcdef0123456789abcdef/backing.ext4";
    if (!strcmp(s->scenario,"path_control")) path="/old\nroot/task-0123456789abcdef0123456789abcdef/backing.ext4";
    r->path_bytes=strlen(path); memcpy(r->path,path,r->path_bytes);
    if (!strcmp(s->scenario,"long_path") || !strcmp(s->scenario,"filename_spoof")) {
        memmove(r->path+300,r->path,r->path_bytes); memset(r->path,'x',300); r->path[0]='/';
        r->path_bytes+=300;
    }
    return 0;
}
static int fake_close(void *state,void *handle,struct failure *f) {
    struct fake *s=state;
    if (handle!=s || s->refs!=1) return fail(f,CLOSE_ERROR,EBADF);
    --s->refs; ++s->total_closed;
    if (!strcmp(s->scenario,"close_error")) return fail(f,CLOSE_ERROR,EINTR);
    return 0;
}

int main(int argc,char **argv) {
 if (argc!=2) return 2;
 struct fake state={.scenario=argv[1]};
 struct operations ops={&state,fake_list,fake_open,fake_read,fake_close};
 struct target target={253,2,777}; struct result r=collect(&ops,&target);
 if (state.total_opened!=state.total_closed || state.refs) r.error.kind=CLOSE_ERROR;
 print_result(&r,&target,state.refs);
 return r.error.kind==OK ? 0 : 2;
}
