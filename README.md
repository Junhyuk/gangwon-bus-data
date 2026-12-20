# 강원 버스 정적 카탈로그

별도 저장소 `Junhyuk/gangwon-bus-data`의 루트용 프로젝트입니다. Python 3.10+ 표준 라이브러리를 사용합니다. 차량 위치, 도착 예정 시간, 시간표, 사용자·기기 데이터는 수집하지 않습니다.

## 오프라인 검증

이 디렉터리에서 실행합니다. 네트워크, 키, Git 변경은 필요 없습니다.

```sh
python3 -B -m unittest -v
sample_dir=$(mktemp -d)
python3 -B synthetic.py "$sample_dir"
```

합성 파일은 임시 폴더의 `latest.json`과 6개 `{city}.sqlite`입니다. 도시당 노선 2개, 경유 3건(방향, 중복, NULL, 빈 노선 포함)입니다. 시각은 UTC 2026-12-21 06:00:00 (epoch 1797832800) 고정이며 `--epoch N`으로 변경할 수 있습니다. 실제 서비스에 사용하거나 이 저장소 루트에 생성하지 마세요. 배포기는 합성 파일이나 외부 DB를 입력받지 않습니다.

## 운영 개시 절차

Actions 작업은 `actions/checkout` v6.1.0과 `actions/setup-python` v6의 전체 커밋 SHA를 사용합니다. 버전 갱신 시 모든 참조를 함께 검토합니다.

1. 운영자가 각 BIS·TAGO의 자동 수집 허용 범위와 쿼터를 확인합니다. 공개 이전에는 6개 도시별 재배포 권한, 출처 표시, 이용 조건도 확인하고 요구되는 문구를 먼저 반영합니다. **승인 전에는 배포를 활성화하지 않습니다.**
2. 검토한 이 프로젝트만 독립 저장소의 `main`에 둡니다. 다른 저장소의 이력·소스, 인증 정보, DB, 테스트 산출물을 포함하지 않습니다. 최초 `latest.json`은 빈 도시 사전이며 이미 운영 중인 포인터·이력을 덮어쓰지 않습니다.
3. Workflow dispatch 기본값 `mode=offline`은 키나 제공기관 호출 없이 합성 데이터만 검증합니다. 승인된 도시만 Actions 변수 `BIS_GANGNEUNG_ENABLED`, `BIS_SAMCHEOK_ENABLED`, `BIS_SOKCHO_ENABLED` 각각을 `true`로 설정합니다. TAGO 수집 승인 후 Actions secret `TAGO_SERVICE_KEY`에 **디코딩된** 키를 등록합니다. 미설정 도시는 호출하지 않고 PermissionError로 표시합니다.
4. 자동 수집만 승인됐다면 **`CATALOG_COLLECTION_ENABLED=true`만 설정하고 `CATALOG_RELEASE_ENABLED`는 끕니다.** 수동 `mode=check` 또는 매주 화·금 06:00 UTC(한국 15:00, Actions 대기 지연 가능)에 실제 자료를 수집하고 이전 집계와 비교해 `checks.json`만 `main`에 push합니다. SQLite는 실행기 임시 디렉터리에서만 생성합니다. 읽기 전용으로 다시 열어 크기·SHA·무결성·건수·원본 일치 여부를 검사한 뒤 실행 종료 시 폐기합니다. 업로드하지 않으며 `latest.json`·Release·변경 이력을 읽거나 쓰지 않습니다.
   - 일시적인 수집 장애가 해소되면 최신 `main`에서 수동 `mode=retry-failed`로 `checks.json`의 실패 도시만 다시 수집합니다(별도 macOS 15 실행기, Python 3.13). 성공 도시의 시각·해시·집계는 바꾸지 않고 요약에 `retained`로 표시합니다. 기준 파일이 없거나 유효하지 않으면 중단하며, 실패 도시가 없으면 요청·커밋하지 않습니다. 이 복구는 전체 smoke 검증을 대신하지 않습니다.
5. 배포 전 `main`에서 `mode=smoke`로 실행합니다. Actions 요약에서 **실제 6개 도시 모두 성공**했는지, 노선·경유 건수와 누락 여부가 정상인지 확인합니다. 전체 요청량을 소모하지만 두 스위치와 관계없이 집계·포인터·파일·이력을 쓰지 않습니다. 로컬에서 승인된 동일 점검은 위 변수를 환경으로 공급한 뒤 `python3 -B delivery.py`입니다. 이전 버전 비교에는 GitHub CLI(`gh`)와 해당 저장소 읽기 권한이 필요합니다.
6. 6개 도시의 수집·재배포 권한 및 smoke 결과를 운영자가 검토한 뒤에만 Actions 변수 `CATALOG_RELEASE_ENABLED=true`로 설정합니다. 이 스위치가 운영자 승인입니다. 이전 smoke 실행 이력을 자동 조회하지 않습니다. `main` 직접 push 및 Release 생성 권한이 필요합니다. 활성화하면 예약 실행은 집계 전용 대신 실제 배포를 수행합니다. 수동 `mode=publish`와 `mode=check`는 각각 해당 스위치가 켜져 있어야 하며 다른 모드로 전환되지 않습니다. 배포 후 raw 포인터, 도시별 Release asset 다운로드, 크기·SHA, 이력을 대조합니다. 예약 수집까지 중지하려면 두 스위치를 모두 끄고 진행 중인 작업도 확인합니다. 두 스위치가 꺼지면 예약 실행은 오프라인 검사만 수행합니다.

## 실패 진단

수동 `mode=probe`는 자동 수집 권한이 설정된 경우에만 이용합니다. 도시별 노선 목록과 첫 노선 경유 정류장을 한 페이지씩만 확인합니다. 다음 페이지가 필요하거나 한 도시라도 누락되면 성공으로 간주하지 않습니다. 정상 12회, 재시도 포함 최대 36회 전송합니다. 이 모드는 Git이나 Release를 수정하지 않으며, 성공해도 전체 수집을 입증하지 않습니다. 이후 `mode=check`의 도시별 최종 상태와 건수를 확인하세요.

## 수집 전용 결과

`checks.json`은 앱이 읽는 `latest.json`과 독립적인 운영용 집계입니다. `schema_version: 1` 및 `checks[city]`만 포함합니다. 도시마다 이번 `status`와 `checked_at`, 마지막 정상 수집의 `verified_at`·`content_sha256`·`route_count`·`occurrence_count`만 기록합니다. 시각은 UTC epoch 초입니다. 최초 성공은 `initial`, 이후 마지막 정상 논리 해시와 비교해 `changed` 또는 `unchanged`입니다. 노선·경유의 이름·ID, 응답, URL, 오류 상세는 저장하지 않습니다.

수집·검증 실패 또는 직전 정상 노선/경유 총건수의 80% 미만이면 `failed`로 표시하고 마지막 정상 수치를 유지합니다. 성공 이력이 없으면 상태와 확인 시각만 표기합니다. 실패 도시가 있으면 집계를 반영한 뒤 실패 종료합니다. 기존 집계 파일이 손상되면 덮어쓰지 않고 중단합니다. 개별 노선 ID·노선별 경유 감소 검사는 원본 비교가 가능한 배포·smoke에서만 수행합니다.

## 입력 및 검증

Actions 요약은 사전 정의한 오류 분류와 수집 단계만 표시합니다. 예를 들어 `HTTP403 (list 0/0)`은 목록 요청 거부, `TAGO99 (stops 12/201)`은 전체 201개 중 12개 노선의 경유 조회를 마친 뒤 99 오류로 중단됐다는 뜻입니다. 로그에 URL·키·응답·오류 원문·노선 ID는 남기지 않습니다. `TLSVerification`(인증서 검증)과 `TLSFailure`(그 밖의 TLS 연결 오류)는 재시도하지 않습니다. 서버 인증서 체인과 실행 환경의 신뢰 저장소를 확인하고, 인증서 검증은 비활성화하지 마세요.

- 강릉 `bis.gn.go.kr`, 삼척 `samcheokbis.busrang.com/bis`, 속초 `bis.sokcho.go.kr`: 노선 목록과 노선별 경유 정류장만 조회합니다. 강릉은 기존 Python의 `/search/route?keyword=&searchBy=route` 및 `/search/route/map` 호출을 사용합니다. 삼척은 2026-12-20 기존 BIS와 90개 노선·4,741개 경유를 대조한 단일 주소로 고정합니다. 오류 문서나 접근 거부 시 주소를 바꾸지 않습니다. BIS 노선 목록은 번호 자연순·ID순으로 정렬하여 반환 순서로 인한 변경 판정을 막되 경유 정류장 순서는 보존합니다. 정렬 도입 첫 회에 기존 집계와 차이가 날 수 있습니다.
- TAGO는 같은 키로 `getCtyCodeList`를 조회한 2026-12-20 기준 강릉·삼척·속초가 없는 것을 확인했습니다. 노선과 정류장을 조회할 때 API 키는 TAGO HTTPS 주소에만 전달합니다. 한 실행에서 연결을 재사용하며 인증서·호스트 이름 검증을 유지하고 리디렉션을 거부합니다.
- 국토교통부 TAGO `BusRouteInfoInqireService`: 원주 32020, 태백 32050, 춘천 32010. 목록과 경유 정류장 각 300행 × 최대 20페이지, 페이지 번호·크기·총합·수신 건수를 검사합니다. 경유 0건은 검증된 페이지의 totalCount=0만 허용하며 빈 본문은 거부합니다.
- 위 세 도시의 TAGO 노선 목록·경유 정류장 페이지가 HTTP 200, JSON `response.header.resultCode=99`이면 실패한 페이지만 다시 요청합니다. 목록 전체에서 최대 2회, 경유 조회는 노선별 최대 2회(1초·2초 대기)입니다. 실행당 도시별 99 추가 요청은 기본 8회부터, 페이지 번호·건수 검사를 통과한 서로 다른 경유 페이지 8개마다 1회씩 늘려 최대 32회로 제한합니다. 목록·중복·불완전 페이지는 한도를 늘리지 않습니다. 다른 일시 오류와 합쳐 페이지당 최초 포함 최대 3회입니다. 한도에 도달하면 `TAGO99`와 단계 및 한도 종류(`PageLimit`, `RouteLimit`, `RosterLimit`, `CityBudget`)를 표시하고 해당 도시의 새 자료를 반영하지 않습니다. 포털 오류 응답(`OpenAPI_ServiceResponse`), 인증·할당량 오류에는 이 재시도를 적용하지 않습니다.
- 모든 요청을 직렬화하고 시작 간격을 최소 0.5초로 둡니다. 일시 오류는 최초 요청 포함 최대 3회입니다. 빈 노선 목록, 경유 조회 누락, 중복 키, 이전 노선 ID 유지율 또는 전체 경유 건수 80% 미만, 유지 노선별 경유 건수 50% 미만은 해당 도시 갱신을 차단합니다. 명시된 빈 경유 목록은 누락과 구분합니다.
- HTTP 429의 `Retry-After`는 초 또는 HTTP 날짜로 해석합니다. 60초 초과 시 대기하지 않고 해당 호스트 요청을 제한 만료까지 중단합니다. TAGO 세 도시는 같은 제한을 공유하며, 다른 호스트는 정상 간격으로 계속 수집합니다.
- 최초 공개(`cities={}`)는 6개 도시 모두 성공해야 합니다. 하나라도 실패하면 Release·포인터·이력 모두 변경하지 않습니다. 이후에는 성공한 도시를 독립적으로 반영하고, 실패 도시는 기존 항목 전체를 유지합니다. 하나라도 실패하면 처리 후 실패 종료하므로 일부 도시가 배포됐을 수 있습니다. 오류 원문·URL·응답은 로그에 남기지 않습니다. 급감이 실제 개편이면 출처 대조 후 정책 변경을 별도 검토하십시오. 기존 포인터 삭제로 검증을 우회하지 마세요.

## 계약 및 복구

v1 `latest.json`의 선택적 최상위 `checks`는 이번 실행의 도시별 비교 결과입니다. 예: `"checks":{"wonju":{"status":"unchanged","checked_at":1797832800}}`. `checked_at`은 UTC epoch 초(수집 시작 기준)입니다. 상태는 최초 등록 `initial`, 변경 `changed`, 동일 `unchanged`, 권한 미설정·수집·검증 실패 `failed`입니다. 기존 배포본이 있으면 전부 실패해도 `checks`만 갱신하고, 기존 `cities`와 Release·변경 이력은 보존합니다. 데이터의 마지막 성공 시각은 `cities[city].verified_at`입니다.

`https://raw.githubusercontent.com/Junhyuk/gangwon-bus-data/main/latest.json`의 `cities[city]`가 가리키는 파일은 `https://github.com/Junhyuk/gangwon-bus-data/releases/download/{tag}/{city}.sqlite`입니다. 태그는 UTC `vYYYYMMDD-HHMMSS`, 시간 필드는 UTC epoch 초(수집 시작 기준)입니다. SQLite user_version=1, metadata·route·occurrence 세 테이블입니다. route_index와 position은 0부터 시작합니다. 시각 없는 순서 보존 논리 레코드의 UTF-8 JSON SHA-256과 실제 파일 SHA-256을 구분합니다.

도시당 최대 64 MiB, 노선 10,000개, 경유 500,000건, 필드당 UTF-8 4,096바이트까지 허용합니다. 내용 변경 여부와 관계없이 기존 Release 파일을 내려받아 크기·SHA·메타데이터·건수·순번을 확인합니다. 누락 또는 손상 시 verified_at도 갱신하지 않습니다. 동일 내용은 기존 태그·파일·changed_at을 유지하고 verified_at만 갱신합니다. 변경 도시 파일만 새 Release에 올립니다. 성공 뒤 포인터와 `history/{tag}.json`(추가·삭제·메타데이터 변경·경유 변경 노선 ID와 순서 변경 여부)을 한 커밋으로 push합니다. Release 생성 또는 push 실패 시 원격 포인터는 바뀌지 않습니다. 미참조 Release가 남을 수 있으므로 원격 main과 이력을 확인하고 새 실행으로 재시도합니다. 기존 Release 자산을 교체·삭제하지 마세요. 잘못된 데이터가 이미 배포됐다면 예약을 중지하고 원인을 수정한 뒤 검증한 새 버전을 배포합니다.
