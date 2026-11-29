# apps/work — 워크스페이스 (개발 중지)

> **⛔ 개발 중지 (2026-11-29): 워크스페이스(work.inazina.localhost)는 실용성이 없다고 판단해 개발을 중지했다. 코드는 지우지 않고 남겨 두었으며, 새 기능 개발과 유지보수는 하지 않는다.**

work.inazina.localhost는 계정/조직, 홈, 내부 메일, 메신저, 캘린더, 드라이브, 문서 협업, 전자결재, 게시판/공지, 프로젝트/업무, 근태/휴가, 연락처를 한곳에 모은 사내 협업 플랫폼으로 구상해 만들던 앱이다.
게임 서비스와 따로 쓰는 로그인과 전용 MySQL을 갖추고 API와 화면 12개까지 만들었지만, 실제로 쓸 일이 없어 중지했다.

## 중지 시점의 상태
- 기능: API(`server/`)와 화면(`src/`)은 만들어져 있고 로컬에서 한 번 시험했다. 실제 사용자 데이터는 없다.
- 기본 꺼짐: `start_all.command`는 `INAZINA_WORK=on`을 주지 않으면 work를 시작하지 않는다. Caddy의 `work.` 블록은 서버가 꺼져 있으면 연결 오류가 난다.
- 별도 저장소: MySQL 8.4(`database/work-mysql/`, 127.0.0.1:3307)와 `.env`의 `WORK_DB_*`, 드라이브 파일(`database/work-files/`).
- 문서: 구상과 결정은 `docs/work-platform-elements.md`, 대외 메일 기획안은 `docs/work-external-mail-plan.md`.

## 다시 켜 보려면 (권장하지 않음)
1. `tools/work_mysql.sh init` (처음 한 번), `.env`에 `WORK_DB_PASSWORD`·`WORK_DB_ROOT_PASSWORD`와 `INAZINA_WORK=on`
2. `tools/work_admin.sh create-admin <아이디>`로 첫 관리자 생성
3. `./start_all.command` 후 `https://work.inazina.localhost` (hosts에 이름 등록 필요)

## 나중에 정리하려면
코드는 일부러 남겨 두었다. 완전히 치우게 되면 다음을 함께 지운다: `apps/work/`, `tools/work_mysql.sh`, `tools/work_admin.sh`, `infra/Caddyfile`의 `work.` 블록, `start_all.command`의 work 구간,
`.env`의 `WORK_DB_*`, 데이터 폴더 `database/work-mysql/`·`database/work-files/`, `brew uninstall mysql@8.4`(다른 곳에서 쓰지 않는다면), `docs/work-*.md`.
