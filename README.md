# 서일대학교 학식 자동 업로드 봇

서일대학교 학생식당의 오늘 메뉴를 카드뉴스로 만들어 인스타그램 [@seoil_haksik](https://www.instagram.com/seoil_haksik)에 올립니다.

## 만든 이유

서일대학교 학식은 에브리타임 등에 올라오지 않고, 접근성이 떨어지는 학교 홈페이지 게시판을 통해서만 확인할 수 있습니다. 학생들이 매일 아침 메뉴를 쉽게 볼 수 있도록 이 프로그램을 만들었습니다.

원본 식단표는 [학교 홈페이지 게시판](https://www.seoil.ac.kr/seoil/598/subview.do)에서 직접 확인할 수 있습니다.

게시판에는 주간 식단표가 이미지로만 올라옵니다. 이 이미지를 Gemini로 읽어서 그날 메뉴만 뽑아내고, 카드 이미지로 만들어 평일 아침 7시에 게시합니다.


> 서일대학교와 무관한 학생 개인 프로젝트이며, 학교의 공식 계정 및 서비스가 아닙니다.

---

## 주요 기능

- 학교 게시판에서 이번 주 식단표 게시글을 찾아 이미지 확보
- Gemini로 식단표 이미지에서 오늘 요일의 메뉴만 추출 (누들, 한식 등 코너별로 구분)
- HTML 템플릿으로 1080x1440 카드 이미지 생성
- 평일 오전 7시에 인스타그램 게시 (주말, 공휴일, 식단표상 휴무일은 건너뜀)
- 같은 날 중복 게시 방지

---

## 동작 흐름

```mermaid
flowchart TD
    A[실행] --> B{평일 & 공휴일 아님?}
    B -- 아니오 --> Z[종료]
    B -- 예 --> C{오늘 이미 게시함?}
    C -- 예 --> Z
    C -- 아니오 --> D[게시판에서 이번 주 식단 글 탐색]
    D --> E[식단표 이미지 확보]
    E --> F[Gemini로 오늘 메뉴 추출]
    F --> G{식단표상 휴무?}
    G -- 예 --> Z
    G -- 아니오 --> H[카드 이미지 렌더링]
    H --> I[GCS 업로드]
    I --> J[인스타 미디어 컨테이너 생성]
    J --> K[07:00까지 대기]
    K --> L[게시 후 임시 이미지 삭제]
```

1. **날짜 확인**: 주말이거나 공공데이터포털 특일 정보 API상 공휴일이면 종료합니다. 공휴일 API 조회가 실패해도 게시를 막지 않고 그대로 진행합니다.
2. **식단 글 찾기**: 게시글 제목 규칙(`주간메뉴(12월 2주)`)에 맞춰 이번 주 글을 찾습니다. 주차는 그 주 금요일이 속한 달과 주차를 기준으로 계산합니다. 글이 아직 없으면 최대 40분간 3분 간격으로 다시 확인합니다.
3. **이미지 확보**: 본문에서 가장 큰 이미지를 원본 그대로 내려받습니다. 실패하면 본문 영역을 3배율로 스크린샷합니다.
4. **메뉴 추출**: Gemini에 이미지와 요일을 넘겨 JSON으로 메뉴를 받습니다. 자주 틀리게 읽히는 글자는 `CORRECTIONS`로 교정합니다.
5. **카드 생성**: `card_template.html`에 날짜와 메뉴를 채워 Playwright로 캡처합니다.
6. **게시**: GCS에 올린 이미지의 공개 URL로 인스타그램 Graph API 컨테이너를 만들고, 게시 목표 시각까지 기다렸다가 게시합니다. 게시가 끝나면 GCS의 임시 이미지는 삭제하고 완료 표시만 남깁니다.

---

## 사용 기술

- `Python 3.10`
- `Playwright` - 게시판 이미지 확보 및 카드 이미지 렌더링
- `BeautifulSoup` - 게시판 목록 파싱
- `Google Gemini API` (`google-genai`) - 식단표 이미지에서 메뉴 추출
- `Google Cloud Storage` - 인스타그램 업로드용 이미지 임시 호스팅
- `Instagram Graph API` - 게시
- `GitHub Actions` + `cron-job.org` - 스케줄 실행

---

## 폴더 구조

```
.
├── .github/workflows/   # GitHub Actions 워크플로
├── main.py              # 전체 실행 로직
├── card_template.html   # 카드 이미지 HTML 템플릿
├── background.png       # 카드 배경 이미지
└── requirements.txt
```

실행 중에 `menu.png`(또는 `menu_original.*`), `temp_result.html`, `inst_feed.png`가 생성됩니다.

---

## 환경 변수

로컬에서는 프로젝트 루트의 `.env`, GitHub Actions에서는 Repository secrets로 설정합니다.

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `GEMINI_API_KEY` | O | Gemini API 키 |
| `INSTAGRAM_ACCOUNT_ID` | O | 인스타그램 비즈니스 계정 ID |
| `ACCESS_TOKEN` | O | Instagram Graph API 액세스 토큰 |
| `GCP_SA_KEY` | O | GCS 접근용 서비스 계정 JSON 내용 |
| `DATA_GO_KR_API_KEY` | | 공공데이터포털 특일 정보 API 키 (없으면 공휴일 확인 실패로 처리하고 진행) |
| `DRY_RUN` | | `true`면 이미지만 만들고 업로드/게시하지 않음 (기본 `false`) |
| `PUBLISH_AT` | | 게시 목표 시각, KST `HH:MM` (기본 `07:00`, 빈 값이면 대기 없이 즉시) |
| `MAX_WAIT_MIN` | | 목표 시각까지 이 시간(분)보다 오래 기다려야 하면 대기하지 않고 즉시 게시 (기본 `90`) |
| `POST_WAIT_MIN` | | 식단 글이 아직 없을 때 다시 확인하는 최대 시간(분) (기본 `40`) |
| `GEMINI_MODEL` | | 사용할 Gemini 모델 (기본 `gemini-2.5-flash`) |

`DRY_RUN=true`일 때는 `GEMINI_API_KEY`만 있으면 됩니다.

---

## 실행 방법

### 로컬에서 테스트

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

`.env` 파일을 만들고 `GEMINI_API_KEY`를 넣은 뒤 실행합니다.

```bash
DRY_RUN=true python main.py
```

업로드와 게시 없이 `inst_feed.png`만 생성됩니다. 주말에 실행하면 바로 종료되니 평일에 테스트하세요.

### GitHub Actions

Repository secrets에 위 필수 환경 변수를 등록하면 됩니다. Actions 탭에서 워크플로를 수동 실행할 수 있고, `dry_run`을 체크하면 게시 없이 이미지만 만듭니다. 실행 결과물(`inst_feed.png` 등)은 Artifacts로 1일간 보관됩니다.

---

## 실행 스케줄

| 트리거 | 시각 (KST) | 역할 |
| --- | --- | --- |
| cron-job.org | 평일 06:30 | 주 트리거. GitHub API로 워크플로 호출 |
| GitHub Actions `schedule` | 평일 06:10 | 백업 트리거 |

두 트리거가 겹쳐도 중복 게시되지 않도록 이중으로 막고 있습니다.

- 워크플로 `concurrency` 그룹으로 동시 실행 방지
- 게시 후 GCS에 `posted/YYYYMMDD` 표시를 남기고, 실행 시작 시 확인

스크립트는 메뉴 추출과 이미지 생성을 먼저 끝내 두고 `PUBLISH_AT`(07:00)까지 기다렸다가 게시합니다.

---

## 문의

- 인스타그램 DM: [@seoil_haksik](https://www.instagram.com/seoil_haksik)
- 버그 제보, 메뉴 오인식 제보: [GitHub Issues](https://github.com/lwjswl/seoil-lunch/issues)

메뉴가 잘못 나왔다면 어떤 날짜의 어떤 메뉴인지 알려주세요.

---

## 라이선스

[MIT License](LICENSE)

이 라이선스는 이 저장소의 코드에만 적용됩니다. 서일대학교 식단표와 학교 관련 이미지·상표의 권리는 각 권리자에게 있습니다.
