# 서일대학교 학식 업로더

서일대학교 학생식당의 오늘 메뉴를 카드뉴스로 만들어 인스타그램 [@seoil_haksik](https://www.instagram.com/seoil_haksik)에 업로드합니다.

> 학교의 공식 계정 및 서비스가 아닌 개인 프로젝트입니다.

---

## 개요

학식 정보가 에브리타임 등에 올라오지 않고 접근성이 떨어지는 학교 홈페이지에서만 확인할 수 있어, 매일 학식을 쉽게 볼 수 있도록 만들었습니다.

원본 식단표는 [학교 홈페이지 게시판](https://www.seoil.ac.kr/seoil/598/subview.do)에서 확인할 수 있습니다.

---

## 동작 방식

평일 아침 6시 30분경 실행되고, 오전 7시에 게시합니다. 주말, 공휴일, 식단표상 휴무일에는 게시하지 않습니다.

1. 학교 게시판에서 이번 주 식단표 이미지를 가져옵니다.
2. Gemini로 오늘 요일의 메뉴를 추출합니다.
3. HTML 템플릿으로 카드 이미지를 만듭니다. (Playwright)
4. GCS에 임시 업로드한 뒤 Instagram Graph API로 게시합니다.

GitHub Actions를 cron-job.org가 호출하는 방식으로 실행하며, 백업으로 Actions 자체 스케줄도 걸려 있습니다. 중복 게시는 `concurrency` 설정과 GCS의 게시 완료 표시로 막습니다.

**사용 기술**: Python, Playwright, BeautifulSoup, Gemini API, Google Cloud Storage, Instagram Graph API, GitHub Actions

---

## 실행

```bash
pip install -r requirements.txt
python -m playwright install chromium
python main.py
```

필요한 환경 변수는 `.env` 또는 GitHub Secrets에 설정합니다.

`GEMINI_API_KEY` `INSTAGRAM_ACCOUNT_ID` `ACCESS_TOKEN` `GCP_SA_KEY` `DATA_GO_KR_API_KEY`(공휴일 확인용)

`DRY_RUN=true`로 실행하면 게시 없이 이미지만 생성하며, 이때는 `GEMINI_API_KEY`만 있으면 됩니다.

---

## 문의

- 인스타그램 DM: [@seoil_haksik](https://www.instagram.com/seoil_haksik)
- 버그, 메뉴 오인식 제보: [Issues](https://github.com/lwjswl/seoil-lunch/issues)

---

## 라이선스

[MIT License](LICENSE)

이 라이선스는 이 저장소의 코드에만 적용됩니다. 서일대학교 식단표와 학교 관련 이미지·상표의 권리는 각 권리자에게 있습니다.
