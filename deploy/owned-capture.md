# Native 출력 캡처 수명 모듈 — 실행 경로 미연결

아래는 dev.2 도입 단계의 설명입니다. dev.4의 명시적 SnapshotLease,
실제 ext4 목적지 예약과 preallocated 캡처 인계는
[disk-spool.md](disk-spool.md)에 추가로 정리했습니다. 실제 채점 경로는
두 단계 모두 아직 미연결입니다.

`app/owned_capture.py`는 전체 stdout/stderr를 외부 private spool에 보존하는
독립 모듈입니다. 현재 executor, admission, 설정과 기능 플래그 어디에서도
호출하지 않습니다. 새 공개 버전은 `0.4.2-dev.2`이며 fingerprint에 모듈
소스를 포함합니다. 이 소스는 배포되지 않았고 운영 12대는 그대로입니다.

메모리 감소, 4병렬 가능 여부, CPU/TLE 일관성 또는 20초 달성을 입증한
변경이 아닙니다. TaskFS, Isolate, 슬롯/메모리/디스크 정책, 언어/출력 한도와
기존 sync/cache flush는 바꾸지 않습니다.

## 소유권 경계

호출자는 정상 native participant의 원본 stdout/stderr 두 fileobject와
검증된 arena의 `st_dev`를 제공해야 합니다. actor 정리가 확인된 이후만
복사합니다. `actor_cleanup_confirmed=True`는 신뢰된 호출자가 전달하는
선행 조건이며, 이 모듈이 Isolate/cgroup 정리를 직접 증명한다는 뜻이
아닙니다. 현재 invocation의 최종 재사용 플래그는 모든 FD 정리 뒤에만
설정되므로, 이후 executor 통합에서 이 두 장벽을 구분해야 합니다.

1. `PrivateSpool`은 기존0700 디스크 디렉터리 아래에 고유 디렉터리와
   job/attempt 소유 기록을 만듭니다. root와 각 파일에 dirfd, inode,
   owner, mode, link count를 확인합니다. 경로 링크를 따라가지 않습니다.
2. `capture()`는 source 버퍼를 flush하고 regular/owner/dev/inode/size/
   mtime/ctime를 고정합니다. 정상 O_TMPFILE의 nlink0과 named source의
   nlink1을 허용합니다. stdout/stderr는 서로 다른 inode여야 합니다.
3. 각 stream 최대128MiB를64KiB 이하 pread/write로 끝까지 복사합니다.
   SHA/전체 크기를 남기고 fsync·0400 sealing·원본 snapshot 재검사를
   수행합니다. 제한을 초과하면 stream 이름·실제 크기가 있는
   `CaptureLimitExceeded`를 던지며, 성공한 부분 캡처로 바꾸지 않습니다.
4. `PendingCapture`는 소비자용 파일 API를 제공하지 않습니다. abort는
   spool만 지우고 원본 fileobject는 호출자 소유로 남깁니다.
5. `close_sources_and_adopt()`는 원본 버퍼를 다시 flush하고 snapshot을
   재검사합니다. 두 source의 close 성공과 `.closed`를 확인한 뒤에만
   `OwnedCapture`를 반환합니다. flush 실패는 typed `CaptureSourceError`,
   close/정체성 미확인은 실패이며 소비자 소유권이 생기지 않습니다.
6. 소유권 이전 뒤 `PendingCapture.close()`는 파일을 지우지 않습니다.
   `OwnedCapture.close()`가 최종 파일 정리를 담당합니다. 결과에는 전체
   bytes/str 대신 작은 불변 metadata와 소유 spool만 남습니다.

이 장벽은 **전달된 두 tracked fileobject**에 대한 것입니다. 호출자가
외부에서 만든 dup FD나 다른 arena FD의 부재는 `.closed`로 증명할 수
없습니다. 이후 통합에서 등록된 모든 arena/child FD를 별도로 정리하고
확인한 다음 기존 arena reset·sync·cache flush·lease 반환을 실행해야
합니다. 원본 inode의 dup FD를 arena 반환 이후까지 보관하면 안 됩니다.

## 디스크와 메모리 계약

spool은 source arena와 다른 device에 있어야 합니다. arena detach 전에
복사본을 완성하므로 stdout/stderr 각각128MiB일 때 외부 복제본만 최대
256MiB와 inode/metadata가 더 필요합니다. 원본 arena4GiB와 기존 trusted
extra/recovery 예약, 입력·정답·checker 복사본도 동시에 남을 수 있습니다.

`max_bytes`는 이 pair의 byte quota이며 **실제 디스크 예약이 아닙니다**.
현 TaskFS 예약은 수정하지 않았습니다. 실제 연결 전에는 외부 spool을
포함하는 disk/inode/headroom admission을 먼저 받아야 하고, arena와
같은 가용 공간을 중복 판매해서는 안 됩니다. 메모리의 file cache도
0이라고 계산하면 안 됩니다. tmpfs에 큰 spool을 두는 방식으로 RAM
사용량을 감추지 않습니다.

이 모듈은 case/job workspace 등 기존 crash recovery가 소유하는 부모
아래에서 사용해야 합니다. 새 영구 보관 정책, 결과 object API, 자동
파일 sweep 또는 새로운 arena 예약을 만들지 않습니다. standalone 모듈의
정상 close 검증은 프로세스 강제 종료 뒤 startup recovery의 증명이
아닙니다. future integration에서 crash/lease loss도 따로 검증해야 합니다.

## 소비와 실패 처리

`iter_chunks('stdout'|'stderr')`는 한 stream당 한 reader만 허용하며
각 block은64KiB 이하입니다. 끝까지 읽을 때 전체 SHA와 seal snapshot을
검증합니다. 중간에 iterator를 종료해도 FD를 닫고 metadata 변화를
검사합니다. 판정 코드는 전체 소비가 확인되기 전에 AC를 확정하면
안 됩니다. bounded `preview()`는 최대256KiB이며 전체 결과를 대체하지
않습니다. full read, 텍스트 decode, URL, Base64, API 또는 해시만으로
AC를 정하는 기능은 없습니다.

reader/copy가 진행 중이면 close는 `CaptureBusy`로 즉시 거부합니다.
다른 thread의 FD를 닫거나 무한히 기다리지 않습니다. 호출자는 iterator를
명시적으로 닫거나 취소를 전달한 뒤 소유자를 닫아야 합니다. 취소는
각 bounded I/O 사이에서 확인하며, 이미 진행 중인 커널 write/fsync를
비동기로 중단하는 기능은 없습니다.

ENOSPC·부분 쓰기·취소·snapshot 변화는 완성 캡처를 반환하지 않고
생성한 정확한 파일만 정리합니다. 외부 inode, symlink, hardlink, 예상 밖
파일/디렉터리가 발견되면 재귀 삭제하지 않고 `CaptureCleanupError`로
보존합니다. 열린 자체 dirfd는 닫지만 cleanup 성공으로 표시하지 않습니다.
이 경우 호출자의 인프라 오류/격리·복구 경로가 필요하며 참가자의 CE/RE로
꾸미거나 admission의 여유를 반환했다고 가정하면 안 됩니다.

## 현재 검증과 남은 작업

회귀는 legal limit의 실제 전체 복사와 독립 stream 한도, 미flush 버퍼,
handoff 전 buffered 변경, flush/close 실패, bounded read/write,
ENOSPC·취소·concurrent read/close, job/attempt 분리, 반복 FD/잔여 정리,
foreign inode/link 보존을 검증합니다. 실제 VM/Isolate/언어별 pressure나
서비스 API 검증은 하지 않았습니다.

다음 변경은 별도 검토 대상입니다. 정상 native participant에만 입력
정규화·file 비교·단계별 admission을 연결하고, 기존 matcher와 MLE/OLE/
TLE 우선순서를 보존해야 합니다. Editor/reference의 v1 Base64와 결과
수명/API는 현재 그대로 남습니다. 이 모듈을 추가했다는 이유로 기존
예약 상수를 낮추거나4병렬을 켜지 않습니다.
