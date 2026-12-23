# 파일 기반 출력의 별도 메모리 예약 후보

버전 `0.4.2-dev.13`의 `JUDGE_NATIVE_FILE_IO_BOUNDED_MEMORY`는 기본 false다.
기존 `JUDGE_NATIVE_FILE_IO=true`와 실제 eligibility가 함께 맞고 출력 한도가
정수128MiB인 경우에만 사용한다. 다른 cap은 기존 native 파일+20L 경로다.
파일 준비가 성공한 실행만 별도 예약을 사용하며 운영 배포·메모리 압력·
CPU/TLE 공정성 또는3~4case 동시 실행을 검증한 변경이 아니다. CPU·2arena·
TaskFS4GiB·출력128MiB·MemoryPool10816MiB·부모12GiB/VM14GiB를 변경하지 않는다.

## 예약 항과 보수적인 출력 생존집합

`L`은 기존 실행 출력 한도다. 참가자와 checker의 stdout/stderr 각각에
적용되는 한도이며 checker 진단 문자열16KiB와 물리 출력 파일 상한을
혼동하지 않는다. `fsize=L+1KiB`와 페이지 반올림은 별도 여유에 포함한다.

기존 process 최대값·512MiB·입력/정답3cost는 유지한다. 출력 항만 기존
`20L` 대신 **`12L + 64MiB`**를 예약한다. 진입 가능한 L은128MiB뿐이므로
이 출력 항은 항상1600MiB이다. 작은 cap의 입력 최대값까지 같은 식으로
일반화하지 않으며 불필요하게 예약을 높이지 않는다.

| 단계 | 동시에 보수적으로 계상하는 출력 파일·캐시 | 출력 힙 |
| --- | --- | --- |
| 준비 | 아직 참가자 출력 없음. 예약한 extents는 파일 logical size0과 구분 | expected/input의64KiB 이하 인코딩 청크. 원문 str은 기존3cost |
| 정상·WA·RE capture | arena stdout/stderr2L + loop backing 캐시2L + host capture2L =6L | source 복사64KiB, snapshot 읽기64KiB, stdout prefix256KiB |
| 기본 비교·WA | 보존 capture2L. 바이트 비교와 Unicode 정규화는 파일을 청크로 순회 | 두 generator의 decode·substring·strip 임시값까지 포함. actual 전체 str 없음 |
| RE·MLE 판별 | capture2L을 순차 스캔 | 청크 decode와 marker 중첩·4000자 tail만 유지 |
| custom checker | capture2L + host actual L + 선택 arena actual/그 backing2L + checker stdout/stderr의 inner/backing4L =9L | 참가자 prefix256KiB + checker prefix256KiB + stderr/stdout16KiB tail의 Unicode 확장 |
| OLE·SIGXFSZ | actor 출력과 backing에 제한+증거 바이트만 있음. host capture를 만들지 않음 | metadata와 prefix256KiB. 전체 출력 decode·비교 없음 |
| setup 실패 | 학생 출력 없음. 기존 Isolate init/launch 진단 경로 | trusted Isolate 진단과 고정 오류는 기존512MiB 범위. 파일 모드 실행을 legacy 비교로 전환하지 않음 |
| 준비 전 지원 불가 | actor0. owner 정리가 확인된 뒤 enum 반환 | 임시 decode/encode를 가진 함수 프레임 종료 후 기존20L로 재예약 |

loop는 direct-I/O를 설정하지 않으므로 inner inode와 backing image의
캐시가 겹치지 않는다고 가정하지 않는다. 활성 checker 경로9L에 직전
참가자 backing 캐시2L을 추가로 중복 계상하고, 한 단위를 더해12L로 둔다.
동일 arena 재사용 여부에 따라 이미 포함한 페이지를 다시 계상할 수 있다.
다른 checker case는 `stage_tree`의 선택case 필터로 복사하지 않는다.

64MiB는 파일 캐시를 대신하는 항이 아니다.64KiB byte 청크와 최대256KiB
Unicode 청크, 양쪽 line generator의 substring·trimmed 값, snapshot의
짧은 read 재결합, 인코딩 청크, prefix256KiB,2000자 WA와4000자 RE tail,
checker 양쪽16KiB 진단·메시지 생성의 중첩을 여러 배로 계상한 힙 여유다.
두 generator 각각의 byte/Unicode/substring을 여러 개씩 세어도16MiB
미만이며 나머지를 추가 여유로 유지한다. 실제 최대 크기 sparse 출력과
Unicode prefix 회귀는 Python 힙만 검사하며 OS 캐시 증명으로 쓰지 않는다.

512MiB는 기존 supervisor·trusted 도구·메타데이터·파일 입출력 여유이고
이 변경에서 감액하거나 출력 캐시와 상계하지 않는다. 기존 job 전체16MiB
preview budget의 Base64 보존(약21.34MiB)과 일시적인 변환도 이 항의 기존
범위로 남긴다. 해당 결과는 case lease 종료 뒤에도 살아 있으므로 B의
해제된 여유라고 계산하지 않는다. 입력/정답 전체 문자열·UTF-8 bytes·
정규화·입력/정답 파일은 기존3cost 및512MiB 범위에서 그대로 계상한다.

`POSIX_FADV_DONTNEED`는 힌트다. 위 식은 활성 출력 working set의 보수적인
예약이고 과거 모든 clean/reclaimable backing 캐시까지 포함한 절대 RSS
상한이 아니다. 즉시퇴거나 메모리 반환을 증명했다고 주장하지 않는다.
실제 cgroup anon/file/dirty/writeback·전체 VM peak·OOM·반복 churn 검증이
별도로 필요하다. 현재2arena/2CPU에서 먼저 검증하며 이를 통과해도 곧바로
3~4case 자격으로 승격하지 않는다.

## 예약·fallback 수명

1. eligibility·정수128MiB 출력 cap·bounded prefix 한도를 확인하고 위 식으로 한 번 예약한다.
   이 단계에서는 CPU·arena·actor를 얻지 않는다.
2. 같은 함수 범위에서 입력·정답을 decode하고 정규화한 뒤 파일을 준비한다.
   `prepare=True`일 때만 owner identity를 가진 private 준비 토큰을 만든다.
3. 같은 예약 안에서 토큰의 owner를 확인해 한 번 실행한다. 성공한 파일
   준비를 다시 수행하지 않으며 결과의 파일 모드 표지가 사라지면 기존
   legacy comparator/checker로 진행하지 않고 quarantine한다. 명시적인
   Isolate setup execution_error는 기존 system_error로 반환한다.
4. `prepare=False`이면 owner close를 확인하고 그 함수가 enum만 반환한다.
   모든 임시 str·owner·프레임과 첫 예약의 수명이 끝난 뒤 원래20L 전체
   예약을 새로 얻고 로컬 raw spool을 다시 decode해 legacy로 한 번 실행한다.
   새 CPU 실행을 재시도한 것이 아니며 함수 프레임/예외 traceback을 담은
   fallback 객체도 전달하지 않는다.
5. 취소·capacity·unknown close는 fallback이 아니다. 기존 raise·quarantine·
   workspace 보존을 유지한다. worker가 불명확하면 살아 있는 예외와 owner를
   유지할 수 있으므로 `check_healthy`에 의한 새 admission 차단이 전제다.

`MemoryPool.stage`는 기존 작은 중첩 요청을 같은 예약에 포함한다. 더 큰
중첩 예약을 요청하거나 일부 unit/CPU/arena를 들고 추가 메모리를 기다리는
upgrade는 하지 않는다. flag 비활성 또는 부적격 경로는 기존20L을 유지한다.
새 flag와 전체 실행 소스는 native fingerprint에 포함한다. canonical
TaskFS·Editor direct fresh-v1·optional helper image의 엄격한 source 검사는
수정하지 않으며 이 변경만으로 별도 SDK/helper 빌드를 강제하지 않는다.

## 0.6.0의 단계별 예약

위 0.4.2 개발판의 단일 최대값 계산을 다음과 같이 변경했다.
유효한 기본 출력 한도를 쓰는 비대화형 파일 채점에만 적용한다.
풀이와 검사기는 순차 실행하므로 동시에 존재하는 자원을 단계마다 계산하고
큰 쪽을 잡는다. 예약은 실행 전 한 번만 하고 정리가 끝나야 해제한다.

- 풀이 단계는 풀이 한도와 7L을 합친다. 위 표의 출력 6L에 1L을 더했다.
- 검사기 단계는 검사기 한도와 기존 12L을 합친다. 직전 풀이의 출력도 포함한다.
- 두 값 중 큰 값에 공통 512 MiB, 출력 힙 64 MiB, 입력과 정답의 3배를 더한다.
- 대화형, 비표준 한도, 파일 방식 미지원 경로에는 이 계산을 적용하지 않는다.
- 입력이 작고 풀이가 2,080 MiB인 경우 64 MiB 단위로 올림하면 3,584 MiB이다.
  3개가 10,752 MiB를 사용한다. 전체 한도가 부족하면 기존 대기를 유지한다.

지정한 wcmp와 testlib의 해시가 일치하고 두 출력이 64 KiB 이하의
안전한 ASCII 범위에서 토큰 단위로 일치할 때만 별도 검사기 실행을 생략한다.
나머지는 원래 검사기에서 판정한다. 실행 오류와 제한 초과 판정이 우선한다.

제출별 실행 파일 원본은 각 실행의 새 작업 공간으로 복사한다. 빈 출력과
검사 파일을 재사용할 때는 원래의 예약, 파일 식별자, 길이 0을 다시 확인한다.
데이터가 쓰인 예약은 재사용하지 않는다. 작업이 종료되면 비어 있는 예약도 닫는다.
