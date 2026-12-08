# Checker 최종 host 파일 예약과 arena 권한 — native 실행 연결

dev.8 통합에서는 기본 비활성인 [Native 파일 경로](NATIVE_FILE_IO.md)가
이 모듈을 checker 실행에 명시적으로 연결합니다. 실제 checker
채점·VM pressure/TLE·속도·메모리 절감이나20초 달성을 검증한 변경이
아닙니다. 운영12대와20L 메모리식·2arena·CPU·모든 시간/출력/개별 파일
한도·checker10초/1024MiB·결과 mapping·argv는 그대로입니다.
버전과 fingerprint는 통합 릴리스에서 함께 관리합니다.

## 정확한 세 경로만 허용하는 별도 정책

기존 `DiskReservationSet.reserve`의 모든 목적지 부모0700, 파일0600/0400
private 계약은 유지합니다. 일반 공개 디렉터리 flag를 추가하지 않습니다.

명시적인 `reserve_checker_case(..., order=N, maxima={input, actual, expected})`
만 아래 **최종 host 경로 세 개**를 생성·예약합니다.

```
job_dir/checker/checker-cases/{N:03d}/input.txt
job_dir/checker/checker-cases/{N:03d}/actual.txt
job_dir/checker/checker-cases/{N:03d}/expected.txt
```

order는 bool이 아닌0..2^31-1 정수입니다. 최소3자리 표기를 그대로 쓰므로
1000 이상도 원래와 같이 표시합니다. 역할별 cap은0..128MiB이며, 추가 역할,
임의 경로, 다른 case/order, 하위 디렉터리를 이 정책으로 허용하지 않습니다.
participant 시작 전에 actual의 cap은 예상 출력량이 아니라 **그대로 유지한
실제 participant 출력 한도 이상**으로 잡아야 합니다.

중간 `checker`와 `checker-cases` 두 조상만 현재 UID·group/world 쓰기 금지의
0700 또는0755를 허용합니다. final case 부모는0700 고정입니다. dirfd walk,
NOFOLLOW, owner/device/inode/nlink, 실제 persistent ext4, 원래 `.taskfs`의
allocation.lock·2GiB recovery·기존 trusted extra를 확인합니다. 모드0750이나
임의 다른 ancestor를 추가 허용하는 정책이 아닙니다.

각 파일은 O_EXCL로 만든 실제 최종 inode에 KEEP_SIZE extents를 확보합니다.
logical size0과 실제 blocks를 구분하며, 예약 lock은 CPU/arena 획득 전에
해제합니다. 가짜 TaskFS 상태·추가 논리 quota로 같은 여유를 중복 판매하지
않습니다. 기존 job WorkspaceRegistry lease는 호출자가 계속 보유합니다.

## host 파일 소유권

`CheckerCaseStaging.reserve(work_root, job_dir, owner, order, maxima)`는 기존
`job_dir/checker`를 신뢰 검사하고 공유 checker-cases와 새 private case를
준비합니다. participant capture와 **별도 reservation set**입니다.

- `reservation_ready()`는 세 실제 inode의 사전 공간과 alias 장벽만 확인합니다.
  아직 실제 participant 결과가 없는 단계에서도 예약할 수 있습니다.
- `write_text`는 이미 decode/정규화한 기존 문자열을 bounded
  UTF-8/surrogateescape로 그대로 씁니다. BOM·개행·공백을 다시 정규화하지
  않습니다. 인코딩·byte cap preflight 후에 같은 예약 inode를 씁니다.
- `write_snapshot`은 caller 소유 `FileSnapshot`의 전체 bytes를64KiB 이하로
  복사하고 source operation을 고정합니다. UTF-8 decode를 하지 않습니다.
- 원래 writer/normalizer alias가 닫힌 뒤 같은 inode를0400으로 fchmod/fsync
  seal합니다. 새로운 writable FD를 외부에 넘기지 않으며, 기존 내부 FD는
  reservation owner만 보유합니다. 다시 writer를 얻을 수 없습니다.
- 크기·mode·mtime/ctime·inode를 seal 시 기록하고 새 snapshot 생성 때도
  일치해야 합니다. seal 뒤 변경한 데이터를 정상 새 source로 채택하지 않습니다.
- 부분 쓰기 실패한 set은 재사용하지 않습니다. 확인된 취소·ENOSPC는 모든
  alias/정체성을 확인한 뒤 전체 set을 닫아 정리할 수 있습니다. unknown close,
  owner/link/path/내용 변화는 정리 성공이나 일반 capacity로 위장하지 않습니다.

host case는 계속0700, source 세 파일은0400입니다. 공유 checker-cases 디렉터리는
다른 case와 함께 쓰므로 이 owner가 지우지 않습니다. exact case만 정리하고,
unknown 추가 파일/foreign inode를 재귀 삭제하지 않습니다.

## 명시적 per-invocation stage context

세 파일 모두 완성·seal된 뒤 `stage_context()`를 만듭니다. 작은 frozen metadata의
arguments는 원래 **input, actual, expected 순서**이며 추가 wire/API 응답이 아닙니다.
원래 canonical `stage_tree`를 그대로 호출한 다음, checker actor 시작 전에만
`apply_after_stage(arena.work, source_root=checker.cwd, command=원래argv,
arena_device=검증한arena_device)`를 호출합니다. host FD 확인 close 후 원래
checker 호출이 이어지며, bridge가 기존 resource 정리와 owner 수명을 관측합니다.

apply는 다음을 검사합니다.

1. source root와 argv 마지막 세 경로가 정확히 일치하고 앞쪽 argv에 다른
   checker case 경로가 없습니다.
2. arena root는 caller가 검증한 별도 finite arena의 device이며 host와 다릅니다.
   이 helper가4GiB arena를 새로 만들거나 그 자체로 qualification하지 않습니다.
3. source snapshots/예약/host seal이 그대로이고, 복사본의 directory owner·mode·
   device와 file regular/nlink1/inode/크기가 맞습니다. FIFO도 nonblocking open
   뒤 거부합니다. 다른 case·추가 파일·symlink/hardlink는 통과하지 않습니다.
4. 세 파일 모두 source와 bounded **byte 정확 비교**합니다. SHA만으로 맞다고
   판정하지 않습니다. 확인 중 path 교체도 dirent와 FD inode 재검사로 거부합니다.
5. 모두 확인된 뒤 선택된 복사본 세 파일만0444, arena root/checker-cases/선택 case
   디렉터리만0755로 바꿉니다. 다른 resource 권한은 건드리지 않습니다.

여기서 host 예약과 arena 복사본은 **다른 inode**입니다. host 원래 inode는
선예약을 유지하며, arena 복사본은 원래4GiB TaskFS 용량·복사 aggregate/file
한도가 담당합니다. 새 inode 복사에 host 예약이 옮겨갔다고 계산하지 않습니다.
추가 host 목적지 예약량은 `input_cap + actual_cap + expected_cap`이며 block
반올림/metadata와 기존 source/capture/arena가 함께 존재합니다.

성공 반환 전에 모든 arena FD와 host snapshot alias를 확인 close합니다.
context 토큰만 invocation 종료까지 남아 host owner의 조기 close를 막습니다.
unknown FD close는 번호를 재시도하지 않고 owner/context를 보존합니다.
활성 apply 중 close는 Busy이며 작업 종료 후 명시적으로 재시도합니다.

권한만 바꾼 뒤 새로6회 fsync하지 않습니다. fchmod/fstat·bounded byte 검증이
실행 전 내용/권한을 확인하며, 원래 canonical 실행 후 sync/cache flush는
그대로입니다. host 실제 예약/0400 sealing의 fsync도 유지합니다. 일회용
arena 복사본의 새로운 crash durability 약속을 만들지 않습니다.

## 실제 연결의 필수 후속 조건

participant CPU/arena를 완전히 반환한 뒤에만 checker의 원래 CPU/arena를
획득해야 합니다. 이 helper는 그 리소스를 얻거나 checker를 실행하지 않습니다.
context/owner를 case 수명에 붙이고, return이 reset 예외로 덮여도 잃지 않아야 합니다.

actor 시작 전 확인된 Unsupported와 완전한 cleanup만 기존 경로 선택에 사용할
수 있습니다. 실제 실행 후 fallback/replay는 허용하지 않습니다. stage path/link/
owner/byte 검증 실패와 unknown close/cleanup은 연결부가 반드시 quarantine와
WorkerUnhealthy로 바꿔 workspace/owner를 보존해야 합니다. 일반 참가자 SE나
체커 거절 코드로 바꾸거나, 오류를 무시한 채 checker를 시작하면 안 됩니다.
취소는 확인 cleanup 뒤 취소 그대로 전달합니다.

회귀는 실제 ext4 host와 별도-device의 unprivileged arena fixture만 사용합니다.
실제 sandbox·checker 실행/언어별 pressure/CPU·TLE qualification과 실제121case
성능 시험은 별도로 필요합니다. 현재 소스만으로20초/4병렬을 주장하지 않습니다.

## dev.15의 좁은 동기화 합침

native 파일 경로가 선택된 경우에만 다음 중복을 합칩니다. 별도 복사/바이트
검증, FD·inode·device·owner 확인, 선할당·출력 한도, 메모리식·CPU·2arena는
그대로입니다. 실측 전 속도 개선이나20초 달성을 주장하지 않습니다.

- checker 세 host 파일은 모든 쓰기 alias의 확인 close 뒤 같은 예약 inode를
  0400으로 바꾸고, 최종 `seal()`의 fsync로 데이터와 inode metadata를 함께
  내구화합니다. 앞선600 상태에서 수행하던 별도 data fsync를 합쳐 세 파일의
  쓰기·봉인 fsync는6회에서3회가 됩니다. `_written`과 seal signature는 최종
  fsync·신원 검사가 성공한 뒤에만 공개하며 그 전에는 checker stage가 거부됩니다.
- 사전 예약은 각 파일의 실제 KEEP_SIZE extents fsync를 그대로 수행합니다.
  부모 디렉터리 fsync만 전체 예약 집합이 만들어진 뒤 같은 dev/inode마다
  한 번 수행하고, 원래 최종 전체 검증을 통과해야 반환합니다. custom checker의
  capture2개·checker3개 예에서는 file fsync5회는 유지하고 parent fsync5회를
  두 unique parent의2회로 합칩니다. 기존 allocation lock 안에서 끝납니다.

최종 sync·alias close가 불명확하면 성공·actor 진입·재사용으로 승격하지
않습니다. partial 예약의 확인 가능한 exact rollback은 기존대로 수행하고,
rollback까지 불명확하면 owner/예약을 격리 보존합니다. 최종 barrier 전의
중단에서는 아직 공개하지 않은 private 파일이 남을 수 있으며, 이를 완료된
checker source로 복원하거나 actor에 넘기지 않습니다. fault-injection 회귀는
이 공개 순서를 확인하며 실제 전원 상실의 저장장치 내구성 자격 시험은 아닙니다.

fsync는 파일 데이터와 inode metadata를 함께 동기화하지만 디렉터리의 이름
내구성은 별도 fsync가 필요하므로 두 종류의 최종 장벽은 모두 유지합니다.
근거: [Linux fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html).
