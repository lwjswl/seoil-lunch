"""서일대 학식 카드뉴스 자동 게시 봇.

흐름:
  평일/공휴일 확인 → 학교 게시판에서 식단 글 찾기 → 스크린샷 → Gemini로 오늘 메뉴 추출
  → 카드 이미지 렌더링 → GCS 업로드 → 인스타 컨테이너 생성
  → (PUBLISH_AT 시각까지 대기) → 게시

환경변수:
  GEMINI_API_KEY, INSTAGRAM_ACCOUNT_ID, ACCESS_TOKEN, DATA_GO_KR_API_KEY
  GCP_SA_KEY    : 서비스 계정 JSON 내용 (없으면 로컬 키 파일 사용)
  DRY_RUN       : "true"면 이미지만 만들고 업로드/게시 안 함 (기본 false)
  PUBLISH_AT    : 게시 목표 시각 KST "HH:MM" (기본 07:00, 빈 값이면 대기 없이 즉시)
  MAX_WAIT_MIN  : 이 시간(분)보다 오래 기다려야 하면 대기하지 않고 즉시 게시 (기본 90)
"""
import json
import logging
import mimetypes
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.cloud import storage
from google.genai import types
from google.genai.errors import APIError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------- 설정
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() == "true"
PUBLISH_AT = os.getenv("PUBLISH_AT", "07:00").strip()
MAX_WAIT_MIN = int(os.getenv("MAX_WAIT_MIN", "90"))

KST = timezone(timedelta(hours=9))
WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]

SITE_ROOT = "https://www.seoil.ac.kr"
BOARD_URL = f"{SITE_ROOT}/seoil/598/subview.do"
HOLIDAY_URL = "http://apis.data.go.kr/B090041/openapi/service/SpcdeInfoService/getHoliDeInfo"
MENU_KEYWORDS = ("학생식당", "메뉴", "식단")
CONTENT_SELECTORS = (".artclView", ".board-view-content", ".view-con", ".bbsV-cont")

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
RETRYABLE_GEMINI_CODES = {429, 500, 502, 503, 504}

# 자주 틀리게 읽히는 글자 교정 (잘못 읽힌 것 → 올바른 것). 발견할 때마다 추가하세요.
CORRECTIONS = {"각두기": "깍두기", "뿜따": "뽕따"}

# 이번 주 식단 글이 아직 안 올라왔을 때 기다리며 다시 확인하는 최대 시간(분)과 간격(초)
POST_WAIT_MIN = int(os.getenv("POST_WAIT_MIN", "40"))
POST_POLL_SEC = 180

GCP_KEY_FILE = "seoil-hakshikbot-826147efed61.json"
BUCKET_NAME = "seoil-haksik-bucket"

GRAPH_VERSION = "v23.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("haksik")


# ---------------------------------------------------------------- 공통 유틸
class NoRetry(Exception):
    """재시도해도 소용없는 오류 (인증 실패 등)."""


def retry(func, *, tries=4, base_delay=2, what="작업"):
    """지수 백오프 재시도. 마지막 시도까지 실패하면 예외를 그대로 던진다."""
    for attempt in range(1, tries + 1):
        try:
            return func()
        except NoRetry:
            raise
        except Exception as e:  # noqa: BLE001
            if attempt == tries:
                raise
            delay = base_delay * 2 ** (attempt - 1)
            log.warning("%s 실패 (%d/%d): %s → %d초 후 재시도", what, attempt, tries, e, delay)
            time.sleep(delay)


def http_get(url, **kwargs):
    def call():
        res = requests.get(url, headers=HEADERS, timeout=20, **kwargs)
        res.raise_for_status()
        return res

    return retry(call, what="HTTP 요청")


def require_env(*names):
    missing = [n for n in names if not os.getenv(n)]
    if missing:
        raise RuntimeError(f"필수 환경변수가 없습니다: {', '.join(missing)}")


# ---------------------------------------------------------------- 1) 공휴일 확인
def _holiday_rows(res):
    """(locdate, isHoliday, dateName) 목록. JSON 우선, 실패하면 XML로 파싱."""
    try:
        items = res.json().get("response", {}).get("body", {}).get("items") or {}
        rows = items.get("item", []) if isinstance(items, dict) else []
        if isinstance(rows, dict):
            rows = [rows]
        return [(str(r.get("locdate")), r.get("isHoliday"), r.get("dateName", "공휴일")) for r in rows]
    except ValueError:
        root = ET.fromstring(res.text)
        return [
            (i.findtext("locdate", ""), i.findtext("isHoliday", ""), i.findtext("dateName", "공휴일"))
            for i in root.findall(".//item")
        ]


def is_public_holiday(now):
    """공휴일이면 True. API 오류는 무시하고 False (게시를 막지 않기 위해)."""
    try:
        params = {
            "serviceKey": os.getenv("DATA_GO_KR_API_KEY"),
            "solYear": now.strftime("%Y"),
            "solMonth": now.strftime("%m"),
            "_type": "json",
        }
        res = http_get(HOLIDAY_URL, params=params)
        today = now.strftime("%Y%m%d")
        for locdate, is_holiday, name in _holiday_rows(res):
            if locdate == today and is_holiday == "Y":
                log.info("오늘은 법정 공휴일(%s)입니다.", name)
                return True
    except Exception as e:  # noqa: BLE001
        log.warning("공휴일 API 조회 실패(무시하고 진행): %s", e)
    return False


# ---------------------------------------------------------------- 2) 식단 게시글 찾기/캡처
def expected_week_label(now):
    """게시글 제목 규칙 '주간메뉴(12월 2주)'에 맞춘 이번 주 라벨 (예: '12월2주').

    그 주 금요일이 속한 달과, 그 금요일의 '몇째 주'를 기준으로 합니다.
    (예: 11/30~12/4 → 12월 1주, 12/7~12/11 → 12월 2주)
    """
    friday = now + timedelta(days=4 - now.weekday())
    return f"{friday.month}월{(friday.day - 1) // 7 + 1}주"


def find_menu_post_url(now):
    """이번 주 식단 글을 찾는다. 아직 안 올라왔으면 POST_WAIT_MIN분 동안 다시 확인."""
    label = expected_week_label(now)
    deadline = time.time() + POST_WAIT_MIN * 60
    while True:
        soup = BeautifulSoup(http_get(BOARD_URL).text, "html.parser")
        for td in soup.select("td.td-subject"):
            link = td.find("a")
            if not link or not link.get("href"):
                continue
            strong = link.find("strong")
            title = (strong or link).get_text().strip()
            squeezed = re.sub(r"\s+", "", title)
            if any(k in title for k in MENU_KEYWORDS) and label in squeezed:
                log.info("식단 게시글: %s", title)
                return urljoin(SITE_ROOT, link["href"])
        if time.time() >= deadline:
            return None
        log.info("'%s' 식단 글이 아직 없어 %d초 뒤 다시 확인합니다.", label, POST_POLL_SEC)
        time.sleep(POST_POLL_SEC)


def _save_original_image(page, el):
    """본문 안에서 가장 큰 이미지를 원본 그대로 받아 저장. 실패하면 None.

    '다운로드 막기'는 보통 우클릭/저장 차단이라, 브라우저가 불러온 이미지 주소로
    직접 요청하면 원본을 받을 수 있는 경우가 많습니다.
    """
    best, best_area = None, 0
    for img in el.query_selector_all("img"):
        area = img.evaluate("e => e.naturalWidth * e.naturalHeight")
        if area > best_area:
            best, best_area = img, area
    if best is None or best_area < 300 * 300:
        return None
    src = best.get_attribute("src")
    if not src or src.startswith("data:"):
        return None
    resp = page.context.request.get(urljoin(page.url, src), headers={"Referer": page.url})
    ctype = resp.headers.get("content-type", "").split(";")[0].strip()
    if not resp.ok or not ctype.startswith("image/"):
        return None
    out = BASE_DIR / f"menu_original{mimetypes.guess_extension(ctype) or '.png'}"
    out.write_bytes(resp.body())
    return out


def capture_menu(url):
    """식단표 이미지를 확보해 파일 경로를 돌려준다. (원본 다운로드 → 안 되면 3배율 캡처)"""
    shot = BASE_DIR / "menu.png"

    def call():
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900}, device_scale_factor=3)
                page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=15_000)
                except PlaywrightTimeoutError:
                    log.warning("networkidle 대기 초과 → 현재 상태로 진행")
                for selector in CONTENT_SELECTORS:
                    el = page.query_selector(selector)
                    if not el:
                        continue
                    try:
                        saved = _save_original_image(page, el)
                        if saved:
                            log.info("원본 이미지 확보: %s", saved.name)
                            return saved
                    except Exception as e:  # noqa: BLE001
                        log.warning("원본 이미지 받기 실패 → 스크린샷으로 대체: %s", e)
                    log.info("본문 영역(%s)을 3배율로 캡처", selector)
                    el.screenshot(path=str(shot))
                    return shot
                log.warning("본문 영역을 못 찾아 전체 페이지를 캡처합니다.")
                page.screenshot(path=str(shot), full_page=True)
                return shot
            finally:
                browser.close()

    return retry(call, tries=3, what="식단표 확보")


# ---------------------------------------------------------------- 3) Gemini로 메뉴 추출
def build_prompt(weekday, display_date):
    return f"""
이 이미지는 대학 학식 식단표입니다. [{weekday}요일]에 해당하는 메뉴만 추출하세요.
각 메뉴는 <br>로 구분해야합니다.

[매핑 규칙]
- 표의 맨 왼쪽 열은 코너 이름(누들 코너, 한식 코너 등)을 나타내며, 여러 행에 걸쳐 세로로 병합되어 있습니다.
- '누들 코너' 영역에 세로로 나열된 모든 메뉴를 하나의 문자열로 합쳐서 "corner": "누들"에 매핑하세요. (예: "냉메밀소바&왕새우튀김 / 블루베리견과류그릭요거트 / 스콘/에그타르트")
- '한식 코너' 영역에 세로로 나열된 모든 메뉴를 하나의 문자열로 합쳐서 "corner": "한식"에 매핑하세요. (예: "제육김치덮밥... / 장어덮밥...")
- 만약 이미지에 '튀김' 코너가 따로 없다면, 메뉴내용을 공백으로 두세요.
- 특수문자 중 & 와 / 같은 구분 표시는 제외하지 말고 유지하세요.

[제외 사항]
- 괄호 등에 들어있는 원산지 표기는 제외하고 출력해야 합니다. (예: (돈육:미국산) 제외)
- `는 텍스트 추출에서 제외하세요. (예: 치킨버거(O) `치킨버거(X) `치킨버거`(X))
- '라이트한 한끼'는 텍스트 추출에서 제외하세요.

한국어 음식명 추출 시 주의사항:
- 쌍자음(ㄲ,ㄸ,ㅃ,ㅆ,ㅉ)을 정확히 인식하세요. 예) 깍두기(O) 각두기(X), 뽕따(O) 뿜따(X)
- 불명확한 글자는 한국 음식명 맥락으로 추론하세요.

추가로, 오늘 날짜({display_date})가 식단표 상에 휴무(재량휴업일, 방역, 공사 등)로 명시되어 있다면 is_holiday를 true로 설정하세요.

출력은 반드시 다른 설명 없이 아래 구조의 JSON 데이터 형식으로만 응답해야 합니다:
{{
  "is_holiday": true 또는 false,
  "menus": [
    {{"corner": "누들", "menu_name": "메뉴내용"}},
    {{"corner": "한식", "menu_name": "메뉴내용"}},
    {{"corner": "튀김", "menu_name": "메뉴내용"}}
  ]
}}
"""


def extract_menu(image_path, weekday, display_date):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
    image_part = types.Part.from_bytes(data=image_path.read_bytes(), mime_type=mime)
    prompt = build_prompt(weekday, display_date)

    def call():
        try:
            resp = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[image_part, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0,
                ),
            )
        except APIError as e:
            if e.code in RETRYABLE_GEMINI_CODES:
                raise
            raise NoRetry(f"Gemini API 오류: {e}") from e
        data = json.loads(resp.text)  # JSON이 깨졌으면 예외 → 재시도
        if not isinstance(data, dict):
            raise ValueError("Gemini 응답이 JSON 객체가 아닙니다.")
        return data

    return retry(call, tries=5, what="Gemini 분석")


def build_menu_html(data):
    blocks = []
    for item in data.get("menus", []):
        corner = item.get("corner")
        menu = (item.get("menu_name") or "").strip().replace("\n", "<br>")
        for wrong, right in CORRECTIONS.items():
            menu = menu.replace(wrong, right)
        if menu and "미운영" not in menu and "품절" not in menu:
            blocks.append(
                f'<div class="corner-column">'
                f'<div class="corner-title">{corner} 코너</div>'
                f'<div class="menu-content">{menu}</div>'
                f"</div>"
            )
    return "\n".join(blocks)


# ---------------------------------------------------------------- 4) 카드 이미지 렌더링
def render_card(menu_html, display_date):
    template = (BASE_DIR / "card_template.html").read_text(encoding="utf-8")
    html = template.replace("{{CURRENT_DATE}}", display_date).replace("{{MENU_CONTAINERS}}", menu_html)
    html_path = BASE_DIR / "temp_result.html"
    html_path.write_text(html, encoding="utf-8")
    out = BASE_DIR / "inst_feed.png"

    def call():
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 1440})
                page.goto(html_path.as_uri(), wait_until="load", timeout=60_000)
                page.evaluate("document.fonts.ready.then(() => true)")  # 웹폰트 로딩 대기
                page.locator("#main-card").screenshot(path=str(out))
            finally:
                browser.close()

    retry(call, tries=3, what="카드 렌더링")
    return out


# ---------------------------------------------------------------- 5) 업로드/게시
def gcs_client():
    raw = os.getenv("GCP_SA_KEY")
    if raw:
        return storage.Client.from_service_account_info(json.loads(raw))
    return storage.Client.from_service_account_json(str(BASE_DIR / GCP_KEY_FILE))


def posted_marker(bucket, now):
    """'오늘 게시 완료' 표시용 작은 파일. 외부 트리거와 스케줄이 겹쳐도 중복 게시를 막는다."""
    return bucket.blob(f"posted/{now:%Y%m%d}")


def upload_to_gcs(bucket, image_path, now):
    blob = bucket.blob(f"feeds/{now:%Y%m%d}_feed.png")
    retry(lambda: blob.upload_from_filename(str(image_path)), what="GCS 업로드")
    return blob


def graph_request(method, path, **params):
    params["access_token"] = os.environ["ACCESS_TOKEN"]
    kwargs = {"data": params} if method == "POST" else {"params": params}
    res = requests.request(method, f"{GRAPH_BASE}/{path}", timeout=30, **kwargs)
    try:
        body = res.json()
    except ValueError:
        body = {"raw": res.text[:300]}
    if not res.ok or "error" in body:
        raise RuntimeError(f"Graph API 오류 ({res.status_code}): {body}")
    return body


def wait_container_ready(container_id, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = graph_request("GET", container_id, fields="status_code").get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"미디어 컨테이너 상태 이상: {status}")
        time.sleep(3)
    raise TimeoutError("미디어 컨테이너 준비 시간 초과")


def wait_for_publish_time():
    """PUBLISH_AT(KST)까지 대기. 이미 지났거나 너무 오래 기다려야 하면 바로 진행."""
    if not PUBLISH_AT:
        return
    hour, minute = map(int, PUBLISH_AT.split(":"))
    now = datetime.now(KST)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    wait = (target - now).total_seconds()
    if wait <= 0:
        log.info("게시 목표 시각(%s)이 이미 지나 즉시 게시합니다.", PUBLISH_AT)
    elif wait > MAX_WAIT_MIN * 60:
        log.info("목표 시각까지 %d분 남아 대기 한도(%d분) 초과 → 즉시 게시합니다.", wait // 60, MAX_WAIT_MIN)
    else:
        log.info("게시 목표 시각 %s까지 %d분 %d초 대기합니다.", PUBLISH_AT, wait // 60, wait % 60)
        time.sleep(wait)


def post_to_instagram(image_url, caption):
    account = os.environ["INSTAGRAM_ACCOUNT_ID"]
    container = retry(
        lambda: graph_request("POST", f"{account}/media", image_url=image_url, caption=caption),
        what="미디어 컨테이너 생성",
    )["id"]
    wait_container_ready(container)
    wait_for_publish_time()
    result = retry(
        lambda: graph_request("POST", f"{account}/media_publish", creation_id=container),
        tries=3,
        what="인스타 게시",
    )
    return result["id"]


# ---------------------------------------------------------------- 메인
def main():
    require_env("GEMINI_API_KEY")
    if not DRY_RUN:
        require_env("INSTAGRAM_ACCOUNT_ID", "ACCESS_TOKEN")

    now = datetime.now(KST)
    weekday = WEEKDAYS[now.weekday()]
    display_date = f"{now:%Y년 %m월 %d일} ({weekday})"
    log.info("작업 시작 - %s%s", display_date, " [DRY_RUN]" if DRY_RUN else "")

    if now.weekday() >= 5:
        log.info("주말이라 제작하지 않습니다.")
        return 0
    if is_public_holiday(now):
        return 0

    bucket = None
    if not DRY_RUN:
        bucket = gcs_client().bucket(BUCKET_NAME)
        if posted_marker(bucket, now).exists():
            log.info("오늘은 이미 게시했습니다. 종료합니다.")
            return 0

    post_url = find_menu_post_url(now)
    if not post_url:
        log.error("이번 주 식단 글('%s')을 찾지 못했습니다.", expected_week_label(now))
        return 1

    menu_png = capture_menu(post_url)
    data = extract_menu(menu_png, weekday, display_date)

    if data.get("is_holiday") is True:
        log.info("식단표상 오늘은 휴무일입니다. 종료합니다.")
        return 0

    menu_html = build_menu_html(data)
    if not menu_html:
        log.error("추출된 메뉴가 없어 게시하지 않습니다. 응답: %s", data)
        return 1

    card = render_card(menu_html, display_date)
    log.info("카드 이미지 생성 완료: %s", card)

    if DRY_RUN:
        log.info("[DRY_RUN] 업로드/게시 없이 종료합니다.")
        return 0

    caption = f"🍱 {now:%Y년 %m월 %d일} {weekday}요일\n오늘의 학식입니다!\n#서일 #서일대 #학식"
    blob = None
    try:
        blob = upload_to_gcs(bucket, card, now)
        post_id = post_to_instagram(blob.public_url, caption)
        log.info("인스타그램 업로드 완료 (Post ID: %s)", post_id)
        try:
            posted_marker(bucket, now).upload_from_string("ok")
        except Exception as e:  # noqa: BLE001
            log.warning("게시 완료 표시 저장 실패(게시는 완료됨): %s", e)
    finally:
        if blob is not None:
            try:
                blob.delete()
                log.info("GCS 임시 이미지 삭제 완료")
            except Exception as e:  # noqa: BLE001
                log.warning("GCS 임시 이미지 삭제 실패: %s", e)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        log.exception("처리 중 오류 발생")
        sys.exit(1)  # Actions를 '실패'로 표시해 알림을 받을 수 있게 함
