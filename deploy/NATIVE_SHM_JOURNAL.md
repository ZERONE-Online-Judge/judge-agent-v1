# Native shm journal — 기본 비활성

`0.4.2-dev.11`의 `JUDGE_NATIVE_TASKFS_SHM_JOURNAL=true`는 기존 native
job-local pool이 켜진 경우에만 사용합니다. `JUDGE_NATIVE_FILE_IO`와 독립이며
기본값은 false입니다. compiler/fresh TaskFS와 Editor는 기존 v1 writer를 씁니다.
디스크 4GiB·inode65536·출력128MiB·2arena·기존 RAM/CPU/예약 식은 유지합니다.

`0.4.2-dev.12`는 journal과 `JUDGE_NATIVE_TASKFS_KERNEL_PROBES`가 모두 켜진
live arena에서만 명시적으로 shm kernel 조회를 활성화합니다. 기본 옵션은 false이고
복구 객체는 활성화를 거부합니다. shm의 mountinfo/FD mount ID·inode·device·geometry만
기존 kernel probe로 읽으며 다른 path/loop association과 복구는 canonical utility를
유지합니다. 정상 umount 명령·전후 부재·I/A/C와 bare inode 장벽은 그대로입니다.

strict 부재 조회는 unknown mount ID·stacked/모호 target·snapshot/open 경합·마지막
path 또는 FD 교체/누락을 ‘부재’로 받아들이지 않습니다. Docker 볼륨 bind 아래의
bare 디렉터리는 실제 parent mount의 하위이고 최종 FD/inode/mount ID가 일치할 때만
허용합니다. 실제 tmpfs에는 완전한 root와 rw/nosuid/nodev를 계속 요구합니다.
이는 dev11 실제 수치와 별개의 미검증 dev12 후보이며 실제 속도 개선을 주장하지 않습니다.

## 기록과 실행 장벽

완성된 native arena에서만 고정0700 bare shm 디렉터리와0600·8KiB journal을
한 번 만듭니다. `state.json` v2 envelope는 token/namespace·arena geometry·
디렉터리 및 journal의 장치/inode·슬롯 규격을 묶습니다. 고정4096B 슬롯 두 개는
envelope hash·canonical state·세대/순번·phase·SHA256으로 정합성을 확인합니다.
공용 `from_state`/allocator/recover는 v1/v2를 구분하며 public geometry는 기존
형태입니다. 무결성 hash는 private root 소유권 검사를 대체하는 인증 키가 아닙니다.

호출마다 다음 세 단계에서 같은 고정 inode를 fsync합니다.

1. I: device 미정 intent를 확정한 후에만 새 tmpfs mount를 시작합니다.
2. A: source/type/flags/크기/inode 한도와 실제 device를 검증하고 확정한 후에만
   actor를 허용합니다.
3. C: caller가 actor·모든 FD 정리를 확인하고, **정상 umount**, 실제 mount 부재와
   같은 빈 bare inode를 확인한 다음 기록합니다. C fsync 전 pool에 반환하지 않습니다.

정상 모델에서 호출당 내구성 sync는 기존7회에서3회입니다. arena 최초 활성화와
최종 전체 폐기에는 별도 sync가 있습니다. mount/umount 횟수·동작은 줄이지 않습니다.
강제/lazy umount, 내용 삭제로 EBUSY 장벽 대체, mount 재사용은 허용하지 않습니다.
설계와 로컬 모델 회귀는 실제 VM 성능·격리·TLE 일관성 자격이 아닙니다.

## 실패와 복구

두 슬롯을 모두 읽고 각각의 checksum/프레이밍·연속 순번·세대·허용 I/A/C 전이를
확인합니다. 손상 슬롯을 무시해 이전 C로 돌아가지 않습니다. reader/writer는
짧은 shared/exclusive flock을 사용하며 mount/umount나 allocation.lock까지
journal lock을 들고 가지 않습니다. 읽기 FD도 한번만 닫고 오류를 숨기지 않습니다.

live owner의 fsync/close/identity 불확실성은 latch로 admission·재사용·삭제를
막습니다. 검증된 소유 folder FD 아래 UNCERTAIN 표지를 best-effort로 남기며,
표지가 비었거나 부분/손상/링크여도 존재하면 복구를 보존합니다. 폴더 신원이
불명확하면 외부 폴더에 표지를 쓰지 않습니다. 불명확한 FD 번호는 다시 닫지 않습니다.

**동일 FS 장애로 journal fsync와 표지 저장이 모두 실패하면 과거 실패를 영속적으로
증명할 수 없습니다.** 새 reader가 보는 유효 C는 이전 fsync 성공 증거가 아닙니다.
표지가 없을 때 정상 두 슬롯·envelope·현재 namespace/mount/device/bare inode와
canonical loop/backing 정체성을 새로 검증한 **전체 폐기**는 허용됩니다. 복구 객체는
actor 실행이나 pool 재사용을 항상 금지합니다. caller가 actor/cgroup/외부 FD와
namespace 참조를 먼저 정리해야 한다는 기존 전제도 그대로입니다. mount 부재만으로
actor 정리를 추정하지 않습니다. I/A 복구는 정상 umount/부재 확인 및 새 C를 거칩니다.

v2 활성화 도중 실패해 v1 state와 새로운 private metadata가 함께 남으면 이전
reader는 unknown 파일로 거부하고 arena를 보존합니다. 이를 정상 v1로 지우지 않습니다.

## 배포 전에 필요한 별도 검증

canonical `taskfs.py` 바이트가 바뀌므로 기존 Editor trusted helper의 source label을
그대로 통과시킬 수 없습니다. `taskfs_docker.helper_source_hashes`와 이미지 label의
**정확 비교는 유지**하며, 새 canonical source로 helper image를 다시 검증해야 합니다.
언어 SDK·컴파일러 프로필을 변경하거나 source 검사 예외를 두지 않습니다.

로컬 회귀는 실제 bounded 파일 I/O와 모델 mount/loop를 사용합니다. 실제 정상
umount/late writer·프로세스 사망/재시작·동시 allocator·장기 FD/churn·1/2 병렬 CPU/TLE,
고정 이미지와 helper provenance·미지원 설정 fallback을 별도 VM에서 확인해야 합니다.
운영12대와 기존 RAM·설정은 이 후보 작업으로 변경하지 않습니다.
