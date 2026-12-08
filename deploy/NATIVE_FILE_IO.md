# Native 파일 출력 경로 — 기본 비활성

`0.4.2-dev.8`의 `JUDGE_NATIVE_FILE_IO=true`는 known-native case와 표준 Isolate
checker를 지원합니다. 기본은 false이며 아직 이미지 빌드·배포·실제 채점
시험을 하지 않았습니다. 현재121case fixture도 checker 경로가 연결됐지만,
이 소스/회귀만으로 그 fixture의 실제 속도 개선을 입증하지 않습니다.

## 좁은 적용 범위

다음 조건을 모두 만족해야 owner/예약을 만듭니다.

- sandbox가 Isolate이며 기존 CpuPool이 존재합니다.
- kind가 participant, mock_judging, participant_preview, verification_trial,
  operator_test 또는 editor_verification입니다.
- checker가 없거나 표준 job/checker의 Isolate checker이며, task_type은 judge,
  다른 명시 protocol은 없습니다.
- reference_output, compiler plan, 별도 fulltext/tail 정책이 없습니다.
- 기존 출력 한도는128MiB 이하입니다. 한도 자체를 변경하지 않습니다.

reference/unknown kind/비표준 checker/compiler/local/다른 protocol은 기존 경로입니다.
기능이 꺼져 있으면 새 owner와 파일 예약을 만들거나 invocation에 새 인자를
전달하지 않습니다. case owner를 공유 executor나 ContextVar에 넣지 않습니다.

## 준비와 자원 계약

입력·정답의 `_spool_case_text`/`_case_text`와 기존 문자열 정규화는 그대로
입니다. 이미 decode된 expected string만 bounded UTF-8/surrogateescape
파일로 작성합니다. file-backed 원래 첫 BOM은 `_case_text`에서 한 번만
제거됐으므로 새 snapshot 비교는 **INLINE_UTF8**입니다. 다시 BOM을
제거하지 않습니다. surrogateescape 외 lone surrogate나128MiB 초과,
미지원 FS는 actor 시작 전 정확히 정리한 뒤 기존 경로로 돌아갑니다.

`job_dir/.case-file-io/<unique-case>`는0700이고 기존 native job registry
lease 안에 있습니다. 실제 ext4 stdout/stderr inode를 TaskFS의 동일
allocation.lock 아래 사전 예약합니다. checker가 없으면 비교용 expected도
private 파일로 만들며 새 목적지 공간은 `2L+encoded_expected_bytes`입니다.
checker가 있으면 불필요한 private expected는 생략하고, 별도 Set에서
실제 최종 input/actual/expected host inode를 participant 전에 예약합니다.
추가 host 공간은 `3L+encoded_input_bytes+encoded_expected_bytes`이며,
`L=128MiB`와 block 반올림·metadata가 포함됩니다.
기존 원본·arena·trusted extra/recovery 공간은 그대로 함께 존재합니다.

기존 `process + 512 + ceil((20L+3*input_cost+3*expected_cost)/MiB)` 예약을
낮추지 않습니다. parent/VM RAM·CPU 수·2arena·Isolate·출력/개별 파일 한도,
sync/cache flush와 초기/회수 정책도 바꾸지 않습니다. 이 단계만으로
4병렬 가능성, CPU/TLE 일관성 또는20초를 입증하지 않습니다.

`0.4.2-dev.10`은 예약 객체마다 최초 root mount의 전체 ext4 검증을 유지하되,
그 객체가 소유한 root/workspace/allocation FD와 mount namespace FD의 수명
안에서만 파일시스템 타입 증명을 재사용합니다. 매 검사에서 namespace,
각 anchor의 FD·장치·inode·mount ID 및 새 parent의 bounded fdinfo를 확인합니다.
다른 mount는 매번 원래 전체 검증을 하며 두 번째 증명이나 전역/TTL cache를
만들지 않습니다. namespace/anchor 변경이나 close 불명확은 증명을 폐기하고
기존 quarantine 경로를 유지합니다. namespace FD도 once-only close와 불명확한
FD ledger의 소유 대상입니다.

이 재사용은 기존 private 감독 프로세스와 정상 unmount 계약에만 적용됩니다.
lazy detach를 허용하는 일반 mount cache가 아니며, TaskFS의 정상 unmount/EBUSY
장벽은 그대로입니다. 경로 재탐색·NOFOLLOW·owner/mode·inode/dev·실제 할당 블록·
크기·alias/lease 검사는 계속 수행하고 디스크/메모리 예약 식은 바꾸지 않습니다.

## 실행 완료와 인계

owner는 memory stage 안에서 case의 모든 새 자원을 소유합니다. invocation
인자로 `_run_command` → `_run_isolate_command` → `_run_isolate_box` →
`_run_isolate_box_in_arena`에 전달하므로 동시 case끼리 상태를 공유하지 않습니다.

유효한 기존 Isolate meta, 비OLE일 때 metadata-only completion을
선택합니다. full stdout/stderr decode를 생략하고 기존 시점에256KiB prefix,
전체 stdout_size, CPU/wall/메모리/timing 및 OOM/OLE 표지를 계산합니다.
OLE/잘못되거나 없는 meta/watchdog도 prefix/측정·실행오류 표지만 읽습니다.
이 결과는 원래 고정된 오류 메시지·판정이 먼저 선택되어 전체 출력 텍스트가
사용되지 않습니다. N+1 OLE나 미측정 출력은 snapshot으로 채택하지 않습니다.
실패한 프로그램을 다시 실행해 텍스트를 복원하지 않습니다.

finally의 새 경로는 다음 장벽을 지킵니다.

1. 원래 exact box cleanup을 확인합니다. 최종 arena 재사용 플래그는 아직 false입니다.
2. 원래 stdout/stderr가 열려 있는 동안 같은 사전 예약 inode로 전체 복사합니다.
   source/copy 정체성·크기·flush·fsync와 원래 두 fileobject close를 확인하고
   adopt한 capture를 **case owner**에 넣습니다.
3. tracked-close wrapper는 underlying close를 한 번만 시도합니다. adopt에서
   close가 불명확했던 파일을 ExitStack이 같은 번호로 다시 닫지 않습니다.
   두 번째 stream·stdin·meta cleanup은 계속 시도합니다.
4. box와 모든 stream 정리가 확인된 뒤에만 actor_cleanup_confirmed를 true로
   설정합니다. 그다음 기존 arena reset/flush·CPU 반환이 수행됩니다.
5. callback 안에서 CPU/arena/checker를 새로 얻지 않습니다. 취소·확인된
   ENOSPC/EDQUOT는 source close와 reset을 마친 뒤 원래 취소/용량 defer로
   전달합니다. unknown close/identity/cleanup은 WorkerUnhealthy와 quarantine이며
   원래 workspace를 보존합니다.

arena reset/lease exit가 return을 예외로 덮어도 capture는 CompletedProcess에만
달려 있지 않습니다. case context가 알려진 private capture/expected를 회수하고,
그 정리까지 확인된 뒤 memory stage를 나갑니다. unknown 정리 owner는 예외에
남겨 복구 대상으로 보존합니다.

## 실제 checker 인계

participant _run_command가 arena reset과 CPU 반환을 마친 다음에만 capture의
stdout snapshot을 같은 최종 checker actual inode에 복사·0400 seal합니다.
input/expected는 기존 normalized input/decoded expected 문자열을 그대로
사용합니다. 이 준비 함수는 CPU/arena를 얻지 않습니다.

case owner가 checker file owner/context와 명시적 CheckerInvocation bridge를
강하게 소유합니다. checker에는 native_files를 전달하지 않습니다. bridge만
4층 호출에 전달하며, canonical stage_tree 직후 exact argv·별도 arena device·
source/copy bytes·선택 case를 검증하고 arena 복사본만0444/0755로 준비합니다.
host/source snapshot FD를 모두 닫고 reservation_ready 뒤 checker actor를 시작합니다.
다른 파일·동기화 정책은 [CHECKER_FILE_STAGING.md](CHECKER_FILE_STAGING.md)와 같습니다.

checker stdout/stderr도 once-only tracked close와 box→모든FD→actor flag 장벽을
사용하지만 capture하지 않습니다. 원래10초/1024MiB와16KiB diagnostic tail을
유지합니다. 기존 string staging/fallback과 file 경로는 같은 실행·결과 mapping을
공유하여 ICPC1/2/4/8, IOI1/2,3/7/timeout/signal/missing-runtime 동작을 유지합니다.
WA actual만 bounded snapshot snippet이며 checker input snippet은 기존 normalized
input입니다. 입력/정답/실제 bytes와 argv 순서는 바꾸지 않습니다.

bridge는 기존 CPU/arena context의 enter/exit 성공만 관측합니다. 실제 획득/
해제 동작이나 수치는 바꾸지 않습니다. checker reset/CPU exit가 return이나
Cancelled/Capacity를 새 예외로 덮으면 cleanup이 불명확하므로 WorkerUnhealthy로
바꾸고 context 토큰·host 파일·capture를 보존합니다. 일반 취소/확인된 용량
부족만 기존 resource cleanup 뒤 context를 닫고 원래 예외로 전달합니다.

## 판정과 화면에 전달하는 결과

정상 capture는 기존 파일 oracle로 byte 정확 비교합니다. stdout의 선두 BOM은
유지합니다. 오답 actual snippet은 bounded snapshot_snippet으로 읽어 CRLF,
Unicode 문자 수·2000자 제한·invalid UTF-8 치환·truncated 개수를 기존 메시지와
같게 만듭니다. input/expected snippet과 기존 message format은 그대로입니다.
private path·추가 hash·file owner는 응답에 넣지 않습니다.

유효 meta의 실패 결과도 같은 파일 캡처를 사용합니다. stdout/stderr snapshot의
bounded 스캔으로 기존 MemoryError 줄 판정·RPython/Node/Main/Java marker,
exit137/SIGKILL 및 명시 OOM 증거의 우선순위를 그대로 적용합니다. stderr가
비었을 때의 Isolate fallback과 4000문자 runtime-error tail도 기존과 같습니다.
이 tail은 오답 snippet과 달리 CRLF·BOM·invalid-byte surrogate를 그대로 보존합니다.
스캔 취소는 파일을 정리한 뒤 전파하고, 정체성 미확인은 workspace를 보존하고
quarantine합니다. TLE/OLE/실행 오류의 원래 판정 우선순위도 유지합니다.

collect_all의 Editor/operator prefix와 총 byte 수,16MiB 결과 예산의 기존
정산 순서도 그대로입니다. TLE 재확인은 이전 attempt의 owner/preview를
정리하고 최종 attempt만 보여주는 기존 순서를 유지합니다.

## 검증 범위

회귀는 fake Isolate/arena와 실제 ext4 private spool을 사용합니다. 실제 privileged
sandbox 실행이나 VM qualification의 증거로 보지 않습니다. 성공 metadata-only,
legacy NaN meta/SIGXFSZ, 파일 기반 RE/MLE/exit124·137, AC/WA·BOM·invalid UTF-8·CRLF
메시지,256KiB preview,128MiB 전체 capture/heap 경계, 원래 memory 값, 순서·취소·
부분 ENOSPC·unknown source close·reset override·TLE 재확인·동시 owner/반복 FD
정리와 기본 false의 기존 동작을 검사합니다.

입력/정답 문자열의 bounded 변환과 예약 축소는 별도 단계입니다. 실제 VM의
압력·페이지 cache·디스크 여유·CPU/TLE와 언어별 검증을 마친 뒤에만 활성화를
검토해야 합니다. 운영12대의 현재 설정은 변경하지 않았습니다.
