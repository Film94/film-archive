# 필름 아카이브 운영 가이드

## 1. 파일 구성

```text
film_archive_apple_bento/
├── index.html                           # 애플 클린 × 벤토 그리드 정적 웹앱 (단일 파일, 읽기 전용)
├── link_audit_report.html               # 판매처·스마트스토어 링크 검수표 (정적 읽기 전용)
├── data/
│   ├── films.json                       # 87종 필름 마스터 데이터 (HTML 내장 데이터와 동일)
│   ├── shops.json                       # 활성 자사몰 및 스마트스토어 수동 매핑 후보
│   ├── labs.json                        # 국내 현상소 25곳
│   ├── url_mappings.json                # 판매처 클릭 URL · 가격참조 official_url · 채널 · 상태 매핑
│   └── remap_queue.json                 # 상품 내림/파싱 실패 시 자동 적재되는 수동 재매핑 큐
├── scripts/
│   └── price_updater.py                 # 2시간 주기 자사몰 가격 재파싱 스크립트
└── .github/workflows/update_prices.yml  # GitHub Actions 스케줄러 (cron: '0 */2 * * *')
```

## 2. 정적 배포

### Cloudflare Pages
1. 이 폴더 전체를 GitHub 저장소에 푸시합니다.
2. Cloudflare Dashboard → **Workers & Pages** → **Create** → **Pages** → GitHub 저장소 연결.
3. Build command: 비워둠 / Build output directory: `.` (루트).
4. 배포 완료 후 `git push` 될 때마다 자동 재배포됩니다.

### Firebase Hosting
```bash
npm install -g firebase-tools
firebase login
firebase init hosting   # public 디렉터리: . / SPA rewrite: No
firebase deploy --only hosting
```

## 3. GitHub Actions 2시간 주기 자동 갱신 세팅

네이버 쇼핑 검색 API는 **2026년 7월 31일부로 종료**되었으므로 별도 API 시크릿을 등록하지 않습니다.

1. GitHub 저장소 → **Settings → Actions → General → Workflow permissions** → `Read and write permissions` 선택 후 저장.
2. 로컬 테스트:
   ```bash
   python3 -m py_compile scripts/price_updater.py
   python3 scripts/price_updater.py --dry-run --force
   ```
3. 채널별 동작 방식:
   - **`shop` / `smartstore_search`**: `official_url`(우선) 또는 `url`이 일반 국내 자사몰(`film09.com`, `root-camera.com`, `allycamera.com`, `29cm.co.kr` 등)인 항목만 **2시간 주기**로 파싱합니다.
     - 필름공구(`smartstore_search`)는 **`official_url`(`film09.com`)**에서 가격을 읽고, 화면 클릭 이동용 **`url`(`smartstore.naver.com/film09/search?q=...`)**은 덮어쓰지 않고 그대로 유지합니다.
   - **`smartstore_manual`**: `paulcamera`, `film_shop`, `novasis`, `waterstone-film-and-camera` 등 자동 조회가 차단되는 스마트스토어 단독 항목은 에러 없이 `manual_keep`으로 건너뜁니다.
   - **`search_fallback`**: 검색 폴백 링크는 자동 조회 대상에서 제외합니다.
   - 요청 간 랜덤 딜레이: `2~5초`

## 4. 상품 내림(`REMAP_NEEDED`) 수동 재매핑 방법

HTTP 404, 삭제된 상품, 가격 파싱 실패가 감지되면 기존 가격은 지워지지 않고 보존되며 `data/remap_queue.json`에 항목이 추가됩니다.

1. `data/remap_queue.json`을 열어 `resolved: false`인 항목의 `film_id`와 `reason`을 확인합니다.
2. 국내 판매처(필름공구, 루트카메라, 엑스캅터, 엘리카메라 등)에서 대체 상품 URL을 찾습니다.
3. `data/url_mappings.json`에서 해당 `film_id`의 `store`, `url`, `official_url`, `channel`, `status: "OK"`를 수정합니다.
4. `data/films.json`과 `index.html`의 `BASE_FILMS` 배열에서 같은 `id`의 `seller`, `url`을 동기화합니다.
5. `data/remap_queue.json`에서 처리 완료 항목을 삭제하거나 `resolved: true`로 바꾼 뒤 커밋·푸시합니다.
## 스마트스토어 자동 가격 갱신 (Apify 무료 플랜)

- 워크플로우: `.github/workflows/update_prices.yml` (매주 월·목 오전 9시 KST 자동 실행 + 수동 `workflow_dispatch`)
- 스크립트: `scripts/apify_smartstore_updater.py` (외부 패키지 불필요, `zen-studio/naver-shopping-scraper` 4개 스토어 배치 1회 호출: Film09 · 폴카메라 · 수석 필름앤 카메라 · 고래사진관, 스토어당 25개)
- 무료 한도 계산: 월 8~9회 × 최대 100개 상품(목록 전용 `includeDetail: false`, $3.99/1,000개) ≈ **$3.19~$3.59/월** (Apify 무료 **$5/월** 크레딧 및 **25회** 한도 이내)
- 필수 설정 1회: GitHub 저장소 `Settings → Secrets and variables → Actions`에 무료 **`APIFY_TOKEN`** 등록
- 안전장치: 토큰 미설정·조회 실패 시 기존 `data/films.json` 및 `index.html`을 덮어쓰지 않고 정상 종료하며, `smartstore.naver.com` 클릭 링크·동일 스토어 할인·최저가 중복 제거 규칙을 자동 유지합니다.
