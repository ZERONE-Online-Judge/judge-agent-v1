# Native private 파일 예약 — 실행 경로 미연결

아래는 dev.4 도입 단계의 설명입니다. dev.6의 checker 없는 native case에
대한 기본 비활성 연결은 [NATIVE_FILE_IO.md](NATIVE_FILE_IO.md)에 따로
정리했습니다. 실제 운영 활성화·VM 압력/TLE 검증은 아직 하지 않았습니다.

`0.4.2-dev.4`는 `SnapshotLease`와 `DiskReservationSet`을 추가합니다.
executor·admission·설정·기능 플래그에는 아직 연결하지 않았습니다.
운영12대, 기존 메모리 예약식,2arena,CPU·시간·출력·파일 한도, Isolate와
TaskFS의 기존 생성·동기화·cache flush·회수 정책은 변경하지 않습니다.
메모리 절감,4병렬 가능성 또는20초 달성을 입증한 릴리스가 아닙니다.

## Snapshot 수명

`OwnedCapture.snapshot_lease('stdout'|'stderr')`는 open 직후부터 reader
토큰을 소유자에 등록하고, `FileSnapshot`의 생성 중인 dup도 먼저
보관합니다. 반환된 lease를 `with`로 읽거나 명시적으로 닫습니다.

- `FileSnapshot.operation()`이 살아 있으면 close는 `SnapshotBusy`입니다.
  원본 read FD·snapshot dup·reader 토큰을 모두 유지하며, 작업 종료 뒤
  같은 lease의 close를 다시 호출할 수 있습니다.
- 실패한 with-exit 뒤에도 `capture.active_snapshot_leases`에 강한 참조가
  남습니다. generator의 finally만 믿고 토큰을 잃지 않습니다. 기존
  bounded iterator/preview도 같은 lease를 사용합니다.
- 실제 snapshot dup close, 원래 read FD close, owner 토큰 반환 순서입니다.
  close가 불명확하면 같은 FD 번호를 다시 닫지 않고 sticky quarantine에
  남깁니다. Linux가 먼저 FD를 닫았을 가능성이 있으므로 번호 재사용을
  추측해 재시도하지 않습니다. capture/예약의 close는 성공하지 않습니다.
- alias를 임의로 dup하거나 외부 writer에 넘기는 행위는 허용하지 않습니다.
  이 모듈이 관리하는 정확한 FD의 종료만 증명합니다. 원래 arena FD들의
  종료와 actor 정리는 미래 executor 통합에서 별도로 확인해야 합니다.

## 실제 디스크 예약

`DiskReservationSet.reserve(taskfs_root, job_dir, owner, destinations,
workspace_root=work_root)`는 **최종적으로 쓸 실제 inode**를 새로 만들어
Linux `fallocate(FALLOC_FL_KEEP_SIZE)`로 공간을 확보합니다. logical size는
0이므로 빈 목적지를 요구하는 정규화와 양립합니다. 각 파일의 byte cap은
최대128MiB, 목적지는 한 set당 최대12개입니다. 큰 bytes/str는 만들지 않습니다.

실제 실행 경로의 anchor는 아래와 같습니다.

- 기존 job lease: `WorkspaceRegistry(work_root).lease(job_dir, 'native')`.
  호출자가 이 원래 lease를 전체 set/capture 정리까지 계속 보유합니다.
  allocator가 가짜 lease나 TaskFS 상태를 만들지 않습니다.
- allocator root: 정확히 `work_root/.taskfs`. canonical
  `WorkspaceRegistry(taskfs_root)`의 `allocation.lock`, `_extra_reservations`
  및2GiB `RECOVERY_RESERVE_BYTES`를 그대로 사용합니다.
- job은 work_root의 즉시 자식이며 기존 registry의 native 경로 규칙을
  따릅니다. 양 root와 job은 현재 UID 소유·group/world 쓰기 금지입니다.
  기존0755 job도 허용하지만 실제 목적지의 중간/마지막 부모는0700입니다.
  예: `job_dir/.case-file-io/case-N/{normalized,stdout,...}`.
- standalone 회귀에서는 allocator root와 workspace_root가 같은 형태도
  허용합니다. 실제 executor 통합에서 `.taskfs` anchor를 대신하는 예는
  아닙니다. 임의의 다른 allocator 경로는 거부합니다.
- 모든 경로는 canonical·NOFOLLOW·dirfd walk·같은 device를 확인합니다.
  생성은 O_EXCL, 파일0600·현재 UID·regular·nlink1이며, 열린 FD와 dirent의
  inode를 계속 비교합니다. 임시 dirfd도 open부터 인계/close까지 추적합니다.

현재 지원은 **Linux x86-64의 persistent ext4만**입니다. fstatfs magic과
fdinfo mnt_id에 해당하는 mountinfo의 정확한 ext4/device를 함께 확인합니다.
ext2/3도 같은 magic을 쓰므로 magic만으로 ext4라 판정하지 않습니다.
tmpfs/ramfs/overlay/xfs 및 미검증 ABI는 선할당 전에 unsupported입니다.
tmpfs KEEP_SIZE로 RAM을 먹고 디스크를 확보했다고 계산하지 않습니다.

allocation.lock 안에서 다음을 검사하고 모든 실제 파일을 선할당합니다.

```
floor = 2GiB recovery + sum(existing TaskFS extra_reserved_bytes)
new_bytes = sum(round_up(each actual destination byte cap, filesystem block))
available_before >= floor + new_bytes
each logical_size == 0
each st_blocks * 512 >= rounded byte cap
available_after >= floor
```

fsync와 실제 extent 확인 후에만 lock을 놓습니다. 이 모듈은 CPU·arena
lease를 얻지 않습니다. 이후 TaskFS 생성은 이미 줄어든 실제 free bytes를
보므로 같은 공간을 중복 판매하지 않습니다. 기존1GiB runtime extra와
2GiB 회수 여유를 낮추거나 새로운 허구 quota 기록으로 대체하지 않습니다.
실제 inode도 모두 선생성하므로 inode 부족/부분 선할당은 actor 전에 실패합니다.

확인 후 외부 writer가 디스크를 소비하는 경합은 여전히 가능합니다. 실제
fallocate ENOSPC/EDQUOT도 정확한 파일·FD 정리가 끝났을 때만
`DiskReservationCapacity`로 분류하여 기존 capacity-defer에 연결할 수 있습니다.
미지원 FS/syscall도 정리 확인 후 `DiskReservationUnsupported`로만 나갑니다.
미래 호출자는 이 pre-actor capability 실패에서 원래 경로를 선택할 수 있지만,
실행 뒤 실패를 참가자 SE로 바꾸거나 조용히 예약 없이 진행하면 안 됩니다.
실제 VM의 약49GiB LV에서 여유가 부족하면 defer가 늘 수 있습니다.

## 목적지 FD와 캡처 인계

`writer = reservation.writer(relative)`는 해당 실제 inode의 CLOEXEC dup을
강하게 추적합니다. 정규화에는 **`writer.normalize(...)`**를 사용해야 합니다.
이 메서드는 normalizer 내부 destination dup까지 같은 소유자에 등록합니다.
정규화가 진행 중이면 writer/set close와 actor-ready는 Busy입니다.
내부 dup이 실제로 닫힌 뒤에만 alias 토큰을 돌려주며, 불명확 close는
writer와 set 전체를 quarantine하고 FD 번호 재시도를 막습니다.

raw int를 받는 standalone `normalize_input_file`도 유지합니다. 그 경로의
불명확 dup close 예외에는 `destination_alias` owner가 남습니다. 예약된
writer FD를 raw-int 모드로 넘기는 것은 이 예약 계약이 아닙니다. 임의의
외부 dup과 buffered writer도 금지합니다.

정규화 실패의 원래 ftruncate(0)는 KEEP_SIZE extents를 해제할 수 있습니다.
writer close는 실제 blocks를 다시 검사하고 `DiskReservationLost`로 표시합니다.
이 set은 actor-ready/재사용이 불가능하며 전체 set을 정리한 뒤에만 다시
admission할 수 있습니다. 취소 중 자동으로 재할당하지 않습니다.

캡처는 다음 순서로 같은 두 최종 inode를 사용합니다.

1. `PrivateSpool`을 만들고 그 실제 stdout/stderr 경로를 각각128MiB로
   다른 목적지와 함께 예약합니다. `use_reserved_outputs(set, paths)`는
   두 경로·job/attempt·parent inode·limit를 모두 검증한 뒤 바인딩합니다.
2. allocator의 원래 RW FD close가 확인되어야 capture가 소유합니다.
   새 파일 생성/truncate/교체 없이, 정확한 예약 inode를 O_NOFOLLOW로
   열어 bounded copy합니다. writer dup도 set에 등록되어 있습니다.
3. 기존 actor cleanup 확인 → 원래 stdout/stderr가 열려 있을 때 full copy
   → 원본 재flush/snapshot 확인 → 두 원본 fileobject close → adopt 장벽은
   그대로입니다. 이 모듈이 arena의 최종 정리 플래그를 먼저 바꾸지 않습니다.
4. `OwnedCapture`가 읽기와 최종 제거를 소유합니다. 그동안 set.close는
   Busy여서 allocator가 같은 inode를 먼저 지우거나 여유를 반환하지 않습니다.
5. 모든 writer/snapshot/iterator alias가 닫힌 뒤 capture.close가 정확한
   stdout/stderr를 제거합니다. 이후 set.close가 나머지 정규화 파일 등을
   제거하고 실제 fd·dirfd 종료까지 확인해야 cleanup_confirmed입니다.

`assert_reserved()`는 extent 정체성만 확인합니다. 미래 actor 진입 전에는
추가로 `actor_ready()`를 호출해야 합니다. 열린 preparation alias가 없고
모든 목적지가 살아 있으며 아직 capture가 소비되지 않았는지 확인합니다.
이것도 실제 actor 락은 아니므로 호출자는 자기 case 수명으로 직렬화해야 합니다.
소비된 예약 set을 다른 actor에 재사용하지 않습니다.

## 동시 디스크 최대치와 남은 checker 단계

`L=128MiB`, `I=최대 입력 bytes`, `A=최대 정답 bytes`일 때 현재 정상
private 캡처2개와 normalized input의 추가 목적지 예약은 `2L+I`입니다.
실제 checker 최종3개(input/expected/actual)도 별도로 예약하고 같은 inode를
stage한다면 추가 `I+A+L`, 총 `3L+2I+A`가 됩니다. 각 파일 block 반올림과
실제 metadata/inode, 기존 원본 input/answer 파일,4GiB arena와 stdin 복제본,
compiler/artifact/cache 및 현재 살아 있는 다른 set도 함께 남습니다.
inline을 별도 raw 파일로 만들면 그 `I+A`도 추가해야 합니다. retained capture는
case 함수가 끝나도 닫기 전까지 공간을 차지하며, admission 해제로 지워지지 않습니다.

**현재 checker의 실제 host 경로는0755 조상/0644 파일이며 이 private API의
권한 규칙과 다릅니다. checker 실행 연결은 후속 단계입니다.** private3파일을
예약한 다음 무예약 새 inode에 복사해놓고 같은 예약이라고 주장하지 않습니다.
selected-case staging·권한 전환·실제 최종 inode 예약의 별도 증명이 필요합니다.
현재 문서의 checker 식은 그 후속 조건을 갖췄을 때의 계산입니다.

## 검증과 한계

회귀는 실제 /data ext4 KEEP_SIZE, size0와 blocks 구분, 원래 allocation.lock,
보호 여유·부분 ENOSPC/EDQUOT·취소·unsupported·755 job/700 private 경로,
exact preallocated capture inode, 동시/반복 FD 정리, initialization 실패,
Busy retry, 실제닫힘+예외+FD 재사용, 정규화 내부 dup, foreign inode 보존을
검증합니다. /tmp가 tmpfs인 환경은 실제 디스크 fixture로 사용하지 않습니다.

외부 root 프로세스/임의 alias를 막는 security boundary가 아니며 신뢰된
agent 내부 전용입니다. kernel write/fsync를 진행 중 강제로 중단하지 않습니다.
프로세스 강제 종료 후에는 기존 job registry/startup recovery가 계속 필요합니다.
unknown close/identity/cleanup은 owner를 보존해 기존 quarantine으로 보내야 하며
정리 성공 또는 참가자 판정으로 꾸미면 안 됩니다. 실제 VM pressure/TLE/CPU와
executor 통합 검증은 아직 하지 않았습니다.

Linux 계약 근거: [fallocate(2)](https://man7.org/linux/man-pages/man2/fallocate.2.html),
[statfs(2)](https://man7.org/linux/man-pages/man2/statfs.2.html).
