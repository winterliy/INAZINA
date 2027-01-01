# INAZINA 운영 환경

두 앱은 GitHub Pages에 배포되고 Mac에서 API, 로그인 및 Discord 봇이 실행된다. 운영 데이터는 Supabase 서울 프로젝트 juelencgvcznegbwkgng의 inazina_live에 있다. Mac의 이전 PostgreSQL DB는 전환 이후 동기화되지 않는다.

- HTS는 https://winterliy.github.io/INAZINA/naru/
- 관리자 콘솔은 https://winterliy.github.io/INAZINA/console/
- Mac 실행 파일은 저장소 루트의 Start-Pages.command다. Tailscale을 연결하고 파일을 한 번 실행한다. 터미널에서 Ctrl+C로 종료한다. start_all.command와 동시에 사용하지 않는다.
- 기존 Supabase.command는 최초 복사용이다. 운영 중에 다시 실행하지 않는다. Connect-Supabase.command는 연결을 검증한 뒤 .env를 갱신한다. .env와 .git/inazina-copy 폴더에는 접속 정보가 있으므로 공유하지 않는다.
- 443은 로그인, 8443은 HTS API, 10000은 콘솔 API다. 각각 127.0.0.1의 14312, 14311, 14310으로 연결한다. 포트 4312나 4313을 직접 공개하지 않는다. Funnel 설정은 백그라운드에 남아 있으므로 이 로컬 포트를 다른 서비스에 재사용하지 않는다.
- Discord 계정 확인에는 개발자 포털의 OAuth2 Redirects에 https://node.tail0357c7.ts.net/oidc/account/discord/callback 이 필요하다.
- 로그인은 Pages에서 시작한다. 별도 로그인 도메인으로 이동한 뒤 일회용 코드를 교환하고 HttpOnly 파티션 쿠키로 세션을 유지한다. 브라우저가 이 쿠키를 차단하면 로그인이 실패할 수 있다. winterliy.github.io 아래의 모든 프로젝트가 브라우저에서 같은 출처이므로 신뢰하는 코드만 배포한다.
- 장애 시 logs/pages-api.log, logs/pages-gateway.log, logs/pages-bot.log를 로컬에서 확인한다. 로그에는 민감한 정보가 포함될 수 있다. 원본을 공개하지 않는다.
- 브라우저 개발자 도구에서 /api/health의 python 값이 connected인지 확인한다. Mac이 잠자기에 들어가면 API와 봇은 응답하지 않는다. DB 용량과 데이터 전송량은 Supabase 사용량에서 확인한다.
