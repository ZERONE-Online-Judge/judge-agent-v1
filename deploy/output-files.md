# 파일 기반 비교·입력 정규화 도우미 — 실행 경로 미연결

아래는 dev.3 도입 단계의 설명입니다. dev.4에서는 SnapshotLease와
예약 목적지의 내부 정규화 dup 추적을 추가했으며
[disk-spool.md](disk-spool.md)의 소유권 계약을 함께 따라야 합니다.
기존 matcher/정규화 결과와 실제 채점 경로 미연결 상태는 유지합니다.

`app/output_files.py`는 `0fb5706`의 OwnedCapture를 바꾸지 않고 추가한
독립 FD 도우미입니다. 버전은 `0.4.2-dev.3`, 실행 fingerprint에는 새
파일의 SHA를 포함합니다. executor의 기존 matcher 본문, MemoryPool,
테스트 수, NativeFS/Isolate/캐시 정리, 설정·기능 플래그와 API는 그대로입니다.
실제 채점 경로 연결, 빌드, 배포 또는 VM 작업은 하지 않았습니다.

## Snapshot의 선행 조건과 수명

`FileSnapshot(fd)`는 **writer가 종료되고 userspace 버퍼가 flush된 private
일반 파일의 raw FD**를 받습니다. fileobject를 받거나 그 버퍼를 임의로
flush하는 API가 아닙니다. 이후 adapter가 buffered fileobject를 제공할
경우에는 먼저 flush/close 계약을 충족해야 합니다. source와 destination에
다른 writer·buffered alias가 있어도 된다는 의미는 아닙니다.

caller 소유 regular FD와 최대128MiB를 확인한 뒤 CLOEXEC duplicate 하나를
보유합니다. dev/inode/owner/link count/mode/size/mtime/ctime을 고정하고
각 operation/read 전후 확인합니다. `size_bytes`는 읽기 전용입니다.
pread는 source offset을 옮기지 않으며 원본 FD는 닫지 않습니다.
명시적인 close로 자체 duplicate만 닫습니다. 작업 중 close는 busy로
거부합니다. 복제 FD를 arena 반환 이후까지 유지하는 용도로 쓰면 안 됩니다.

## 기존 판정과의 동등성

`outputs_match_files(expected, actual, expected_origin=...)`는 예상 출력의
출처를 반드시 명시하게 합니다.

- `FILE_BACKED`: 원래 `_case_text`의 file/URL 동작에 맞춰 처음 UTF-8
  BOM 한 개만 제외한 뒤 UTF-8/surrogateescape로 해석합니다.
- `INLINE_UTF8`: 이미 decoded된 inline str를 UTF-8/surrogateescape로
  표현한 bytes입니다. 처음 U+FEFF를 그대로 보존합니다. 아직 inline
  adapter는 구현하지 않았습니다. 이 방식으로 round-trip 불가능한
  Python lone surrogate는 별도 fallback/정책 없이 바꾸면 안 됩니다.
- 실제 출력은 UTF-8/surrogateescape이며 BOM을 자동 제거하지 않습니다.
  checker 경로의 별도 `_strip_utf8_bom`을 이 함수에 섞지 않습니다.

처음에는 출처 정책을 적용한 bytes 전체를 chunk별 직접 비교합니다.
다르면 bounded incremental decode로 Unicode outer strip의 byte 범위를
찾고, LF만 줄 경계로 삼아 각 줄의 Unicode rstrip 범위를 하나씩 생성합니다.
그 범위를 다시 bounded byte 대조합니다. UTF-8/surrogateescape는 남긴
bytes를 정확히 round-trip하므로 해당 범위의 byte 비교는 기존 str 비교와
같습니다. 해시 일치만으로 AC를 정하지 않습니다.

전체가 비어 있어도 기존 generator처럼 빈 줄 한 개를 만듭니다. 내부
빈 줄의 개수와 내부 줄의 앞쪽 공백을 유지합니다. Unicode line separator는
LF로 바꾸지 않습니다. 한 줄이128MiB여도 줄 전체나 모든 span 목록을
저장하지 않습니다. decoder의 최대3바이트 carry와 각64KiB 이하 chunk,
한 줄의 offset·숫자 상태만 유지합니다. logical LF가 매우 많은 비동일
출력의 Python 처리 비용은 별도의 성능 검증이 필요합니다.

## 입력 정규화

`normalize_input_file(source, destination_fd, origin=...)`는 동일한 출처
정책으로 읽고 U+FEFF를 전부 제거하며 NBSP를 ASCII space로 바꿉니다.
invalid UTF-8는 surrogateescape round-trip을 유지합니다. 이는 기존
`_normalize_input_text`와 stdin의 encode 정책을 대조한 결과입니다.

destination은 빈 private regular raw FD여야 하며 append, source와 같은
inode, 열린 다른 writer/buffered alias는 금지합니다. 자체 CLOEXEC duplicate로
쓰기 때문에 caller의 FD 번호가 재사용돼도 외부 파일을 쓰거나 truncate하지
않습니다. 성공 직전 caller FD와의 정체성도 확인합니다. source/destination
offset과 caller FD는 유지합니다. 결과는 전체 크기와 SHA metadata이며
full bytes/str를 반환하지 않습니다.

모든 pwrite는64KiB 이하이며 짧은 쓰기를 처리합니다. 출력 크기는 원본
크기 이하·최대128MiB입니다. 취소·디스크 부족·변경 감지 시 자신이 확인한
정확한 destination inode만0바이트로 되돌립니다. 정체성이 바뀌어 rollback을
확인할 수 없으면 typed 인프라 실패로 남기며 부분 성공으로 반환하지 않습니다.
호출자가 소유한 destination 경로나 FD를 지우거나 닫지 않습니다.

## 아직 보장하지 않는 범위

source/destination byte cap은 디스크·메모리 예약이 아닙니다. page cache,
추가 spool의 실제 용량/inode와 source/reader 수명은 후속 admission에
포함해야 합니다. 취소는 bounded I/O 사이의 협력 방식이며 이미 진행 중인
커널 I/O/fsync를 강제로 중단하지 않습니다. SHA/mtime 검사는 알려지지 않은
다른 writer를 허용하는 동기화 장치가 아니며 exclusive writer 선행 조건이
필수입니다.

이 검증은 local synthetic 파일/기존 matcher oracle과 비교한 함수 회귀입니다.
tracemalloc의 Python heap 검사는 cgroup·page-cache peak의 증명이 아닙니다.
Editor/reference/결과 전송/API는 변경하지 않았고 실제 arena FD 정리와
OwnedCapture 연결도 하지 않았습니다. 후속 연결은 박스 cleanup 성공 후
copy→tracked FD close/adopt→기존 ExitStack의 모든 FD 정리→원래 arena
release 장벽을 유지해야 하며, 기존 최종 cleanup 플래그를 미리 켜면 안 됩니다.

운영12대와 RAM/디스크·CPU 정책은 유지합니다. 이 도우미만으로 메모리
예약을 낮추거나4병렬/20초 달성을 주장하지 않습니다. 실제 단독·2·4 부하의
CPU/TLE 경계와 VM pressure는 별도 승인·검증이 필요합니다.
