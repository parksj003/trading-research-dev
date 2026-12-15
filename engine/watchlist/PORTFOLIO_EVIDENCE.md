# Phase 1A 게시 증거 기록기

개발용 오프라인 도구다. 공식 발행, 원장, 연구 capture와 evaluate, 앱에 연결하지 않는다.
CLI 기본값은 OFF다. 합성 시험만 허용한다. 운영 자료 수집과 평가에는 각각 별도 승인이 필요하다.

## 입력과 신뢰 경계

- 시장과 거래일별로 전체 이력이 있는 읽기 전용 Git 복사본과 저장소 밖의 전용 비공개 루트를 사용한다.
  입력 원문, 백업, 검토 증빙은 Git이나 앱에 올리지 않는다.
  --repo에 하위 폴더를 지정해도 Git 최상위 경로를 기준으로 검사한다. 별도 저장소, bare 저장소,
  Git 관리 폴더 안의 증거 및 복원 경로도 거부한다. 잠금 전에 경로를 검사하므로 실행 중 다른 사용자가
  경로를 교체할 수 없는 전용 디렉터리를 사용한다.
- 신뢰하는 수신기가 main의 push를 인증하고 사건을 분류해야 한다. JSON 필드는 id(문자열), kind,
  timestamp(게시 시각), before와 after(전체 커밋 SHA), ref(refs/heads/main), activity_type(push)다.
  최초 publish 뒤 correct와 withdraw는 직전 유효판, republish는 철회된 판의 source_commit을 덧붙인다.
  강제 푸시, 순서 불명, 누락, 시계 이상은 격리한다. 철회는 별도 인증된 근거가 있어야 한다.
- 발행판 관측 때 설정 증명 commit, engine_commit, screen(SCREEN_KEYS 전체), observed_at,
  source_sha256을 함께 제공한다. 최종 선택판에 누락되면 검토할 수 없다. 이미 기록한 사건은 수정할 수 없다.
- 수신 인증, 실제 설정 원문과 해시의 대조, 전체 사건의 누락 여부, UTC 시계 신뢰는 외부 책임이다.
  이 도구는 해당 원문이나 서명을 직접 가져오거나 인증하지 않는다. 해시 형식과 자료 간 일관성만으로
  실제 운영 증거를 인정하지 않는다. 과거 게시물에 임의의 관측 시각을 붙이지 않는다.

## 합성 시험과 절차

engine에서 python -m pytest -q tests/test_portfolio_evidence.py 로 합성 시나리오를 확인한다.
CLI 형식은 python -m watchlist.portfolio_evidence COMMAND --root ROOT --market KR --session YYYY-MM-DD 이다.
격리된 합성 실습 프로세스에만 PORTFOLIO_EVIDENCE_ENABLED=true 를 지정한다.
Python 함수 직접 호출에는 CLI 플래그가 적용되지 않는다.

1. observe에 --repo REPO --input EVENT --settings PROOF를 준다. 철회에는 설정을 생략한다.
   최초 관측과 검증 완료를 구분하고 검증 완료 시각을 available_at으로 사용한다.
   manifest, summary, candidates, sectors의 원본 바이트를 보존한다. 반환값은 사건 색인의 SHA-256이다.
2. 독립 검토자가 장 마감 이전 또는 같은 시각부터 다음 개장 1분 전까지의 전체 이력을 대조한다.
   review에 --repo REPO --input ATTESTATION을 준다. 필드는 scope(예시 KR/2026-10-30),
   start, observed_through, activity_ids(저장한 전체 ID), index_sha256, coverage_sha256,
   complete(참)다. 검토 종료는 마감 기준 이상이고 현재 시각 이하여야 한다.
   마감 기준과 같은 시각의 새 게시는 선택하지 않는다. 마감 전 게시가 뒤늦게 발견되면 중단한다.
3. 기록을 정지한 상태에서 checkpoint 출력값을 별도 변경 방지 저장소에 보존한다.
   사건 색인과 검토 기록을 함께 포함하므로 observe 출력과 다르다. 추가 사건마다 갱신 이력을 남긴다.
   ROOT/publication-evidence-v1 전체와 Git 이력, 원문 증빙, 계산 환경을 함께 백업한다.
   별도 루트로 복구 후 verify --expected DIGEST로 외부 최신값과 비교한다. 복구본 자체에서 뽑은
   값으로 최신성을 판정할 수 없다. 검증 성공은 검토 승인이나 평가 허가를 뜻하지 않는다.
4. 별도 승인된 소비자는 reviewed_input(Path(ROOT) / FORMAT, market, session, digest)으로
   계약과 검토 이후 사건을 다시 확인한다. 검토 JSON을 직접 넘기지 않는다. 마감 전 사건이 뒤늦게
   발견되면 기존 검토를 보존하고 해당 세션을 격리한다. 이미 전달된 자료의 취소는 자동화하지 않았다.

## 운영 전 남은 작업

인증된 수신 경로, 누락 감시, 외부 증명 보관, 승인자 분리, 원본 접근 권한, 복원 훈련,
Linux 잠금과 장애 시험이 필요하다. 저장량은 발행판별 원본 합계의 약 4/3에 JSON과 검토 기록,
Git 이력, 백업을 더해 산정한다. 사건 수와 바이트를 감시하고 용량 부족 시 삭제 없이 중단한다.
연구 summary의 4,000,000바이트 제한은 이 증거 저장소의 총량 제한과 별개다.
