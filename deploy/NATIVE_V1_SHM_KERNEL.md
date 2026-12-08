# Native v1 공유 메모리의 커널 조회 후보

`0.4.2-dev.16`은 `native_taskfs_reuse=true`,
`native_taskfs_kernel_probes=true`, `native_taskfs_shm_journal=false`인
새 Native pool arena에서만 `NativeKernelShmTaskFilesystem`을 사용한다.
기존 옵션의 기본값은 false이고 공개 배포나 성능 자격을 의미하지 않는다.

변경 범위는 해당 live arena의 `self.shm` 읽기뿐이다. 기존 strict 커널
mount 조회가 열린 FD의 mount ID·device·현재 경로 inode와 snapshot을
대조하고, stacked mount·알 수 없는 ID·경합·symlink·누락은 거부한다.
실제 tmpfs는 whole-root·rw/nosuid/nodev·source·device·크기를 검증한다.
정상 umount 뒤 bare 경로는 Docker volume bind 아래일 수 있으므로
containing mount를 허용하되 FD와 경로의 신원을 다시 검증한다.
현재 스레드와 프로세스의 mount namespace도 저장한 namespace와
조회 전후 모두 같아야 한다. 조회 결과·loop association은 캐시하지 않는다.

canonical `taskfs.py`는 수정하지 않는다. 할당·정상 mount/umount·EBUSY·
v1의 세 번 상태 기록과 일곱 fsync·호출별 새 tmpfs·actor/FD cleanup·
quarantine·자원식은 유지한다. `from_state`는 canonical 객체를 돌려주고
최종 `close`도 커널 조회를 비활성화한 뒤 canonical 경로를 사용한다.
Editor의 fresh-v1 경로와 저널 경로는 그대로다. 이 변경의 Native pool
소스와 공개 버전은 기존 runtime fingerprint에 이미 포함된다.

기존 source의 D warm 두 추적에서는 shm 내부 findmnt 972회가 각각
누계 2.886초·2.926초였다. 실행 명령이 없는 구간과의 교집합은
1.601초·1.674초다. 이 값은 새 커널 조회 비용을 뺀 순수 절약량이나
새 source의 실제 지연 예측이 아니다. 중첩 시간을 합산하지 않는다.
이 후보는 로컬 모의 검증 단계이며 실제 CPU/TLE·격리·20초 목표나
3~4case 동시 실행 자격을 주장하지 않는다.

## dev.20: 정상 live shm 해제의 errno 진단

Source19 실제 121 시험에서 pool reset 중 `umount exit=32`가 관측됐다.
이전 예외는 대상과 syscall errno를 보존하지 않았으므로, 소스상 `shm`
해제 후보라는 추론을 실제 실패 대상의 확정으로 취급하지 않는다.
FD 증가와 loop 보존 역시 quarantine의 결과일 수 있다. EBUSY나 누수를
그 값만으로 확정하지 않는다.

`0.4.2-dev.20`은 fresh native v1 live shm 분기만 기존 image-built
`zoj-taskfs-flush --umount-shm <절대 경로>`로 호출한다. 부모의 strict
mount/path/device/namespace 검사와 닫힌 FD의 mount ID 대조 뒤에만
호출한다. C 모드는 경로 길이·제어문자·canonical 경로·소유한 디렉터리와
정확한 `task-<32자리 hex>/shm` 형태를 확인하고 `umount2(path, 0)`를
딱 한 번 실행한다. 성공은 `0\n`, 실패는 즉시 보존한 errno 숫자와 LF만
반환한다. 잘못된 응답·helper 오류·15초 timeout은 unknown으로 보존한다.
기존 subprocess의 timeout/kill/reap 경계를 유지하고 자동 재시도,
강제·lazy unmount, 실패 후 재사용은 추가하지 않는다.

성공 경로의 전수 `/proc` 스캔은 없다. 실패 때에만 경로·mount ID·device·
namespace의 전후 동일성과, worker 및 관측된 자손(중첩 PID namespace
포함)의 FD/device/mount·cwd·root·mmap 참조 개수를 남긴다. argv, raw
예외, 경로, maps 원문, 환경은 출력하지 않는다. PID/startticks 재확인,
1024 PID·8192 FD·maps 총 1MiB·250ms 검사 예산을 두며 권한 오류,
상한, 소멸 경합은 `owned_process_scan_complete=false`로 표시한다.
개별 커널 읽기를 중단하는 hard realtime 보장은 아니며, 보이는 프로세스의
제한된 진단이다. `kernel_reference_absence_proven`은 항상 false이고,
0개 관측도 과거 참조 부재·정리 성공·재시도 허가로 승격하지 않는다.
fork/exec 사이의 잠깐 존재한 CLOEXEC 참조는 이미 사라져 보이지 않을 수 있다.

정상 해제 뒤 strict absence → rmdir → C 기록, 일곱 fsync는 유지한다.
canonical `taskfs.py`, `taskfs_identity.py`, fresh allocation, recovery,
최종 close, loop 증명, 자원/MemoryPool/CPU/TLE 한도는 바꾸지 않는다.
기존 helper의 단일 FD flush 인자·출력 없음·64/65/70/71 종료 ABI도
그대로다. 새 syscall 모드에 관한 회귀는 LD_PRELOAD 대역을 사용하며
실제 mount/umount나 사용자 제출을 실행하지 않는다.

C source 변경은 기존 `verify_flush_helper`의 source/binary manifest와
runtime fingerprint에 묶인다. 이전 COPY-only 이미지의 helper를 상속한 채
C source만 교체하면 strict 검증이 실패한다. 실제 Source20 이미지 준비는
기존 `runtime-build/install-taskfs-flush.py`의 compiler/flags/schema를
유지하여 helper와 manifest만 다시 생성해야 한다. SDK나 컴파일러를 바꾸지
않으며, 로컬 회귀는 실제 이미지 검증을 대신하지 않는다.

## dev.21: 확인된 같은 slot reset의 짧은 EBUSY 재시도

Source20의 별도 실제 B2 시험에서는 errno 16이 보존됐다. 당시 진단의
전후 mount/path/device/namespace는 같았지만 프로세스 스캔은 incomplete였다.
관측된 참조 0개는 참조 부재 증명이 아니다. fork/exec 중 잠깐 남은 FD라는
설명은 가설이며 이 변경은 원인을 확정하거나 없어진 참조를 추정하지 않는다.

실제 TaskFS/Docker 게스트 커널은 Root의 `ROOT-GUEST-KERNEL.private.json`에
기록한 `6.8.0-151-generic x86_64`다. PVE 호스트 `6.17.13-2`와 구분한다.
[upstream v6.8의 do_umount](https://github.com/torvalds/linux/blob/v6.8/fs/namespace.c#L1707-L1801)는
정상 분기에서 busy를 확인한 뒤 대상 해제를 결정한다. 다만 그 전에
`shrink_submounts`가 있으므로 EBUSY를 모든 커널 상태의 무변경 보장으로
설명하지 않는다. 매 시도 전 예상하지 않은 하위 mount를 거부한다.
[stable v6.17.13](https://github.com/gregkh/linux/blob/v6.17.13/fs/namespace.c)도
별도로 읽었지만 게스트 바이너리 근거로 사용하지 않는다. Ubuntu의 정확한
`Ubuntu-6.8.0-151.151` 원문 조회는 현재 도구에서 실패했으며 벤더 패치와
실행 바이너리의 동등성은 미확인이다.

`0.4.2-dev.21`은 `NativeTaskFSPool._reset`의 확인된 같은 slot에서만
재시도 callback을 전달한다. 정확한 fresh `NativeKernelShmTaskFilesystem`
또는 정확한 `KernelVerifiedTaskFilesystem`의 해당 객체를 명시적으로
선택한다. TypeError를 잡아 다른 호출로 다시 실행하지 않는다. callback은
actor 및 모든 FD 정리 표지, slot/arena 소유, busy 등록, poison/close 상태,
kernel/v1 정책을 매번 다시 확인한다. gate가 false이거나 바뀌면 추가
syscall은 없다. 불완전한 mount intent(device 없음)는 재시도하지 않는다.

정상 `umount2(flags=0)`의 확정 errno가 EBUSY일 때만 첫 시도 포함 최대
4회다. 첫 EBUSY 관측 뒤 250ms, 시도 사이 최대 20ms backoff를 두며,
모든 helper는 첫 해제 진입부터 계산한 같은 15초 deadline의 잔여 시간만
받는다. retry child에는 두 deadline 중 짧은 값이 적용된다. 시간 초과,
EINVAL/EIO/EPERM/EINTR, 잘못된 응답, 취소, 알 수 없는 오류는 재시도하지
않는다. subprocess.run의 kill/wait 완료 뒤에만 다음 시도로 넘어간다.
프로세스 생성·커널 읽기의 hard realtime 완료를 새로 보장하지 않는다.

각 시도는 기존 namespace·mount ID·device·path inode·tmpfs 정책·크기와
같은 receipt를 다시 확인하고, probe FD를 닫은 뒤 child를 실행한다.
성공은 기존 strict mount 부재 → rmdir → C 기록까지 완료해야 한다.
재시도 성공만 고정 숫자 JSON을 남기며 `kernel_reference_absence_proven`은
false다. 최종 실패는 기존 bounded 진단과 errno/시도 수를 보존하고 pool을
poison/quarantine한다. 알 수 없는 errno는 0으로 꾸미지 않고 생략한다.
실패 진단의 별도 최대 250ms 관측 예산은 helper 재시도 허가가 아니다.

C helper와 manifest schema, canonical create/recover/final close, journal,
loop 증명, 세 번 receipt/일곱 fsync, MemoryPool·CPU·시간·출력 제한은
Source20과 바이트 동일하다. 직접 `_close_shm()` 호출은 기존 한 번의
시도이고 최종 close는 기존 canonical 분기다. 로컬 회귀는 실제 mount나
제출 없이 busy→성공, 상한, identity/gate 변경, 취소, child kill/reap,
반복 FD 정리를 확인한다. 실제 재현 해결·속도·3case 자격은 별도 시험이다.
