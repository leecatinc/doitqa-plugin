# DoItQA 플러그인

Claude Code용 플러그인입니다. DoItQA 원격 MCP 연결과 작은 사용 스킬을 함께 설치합니다. API 키는 쓰지 않고, 브라우저에서 로그인해 연결합니다.

## 설치

Claude Code에서 마켓플레이스를 추가하고 플러그인을 설치합니다. 저장소를 내려받아 쓰는 경우 주소 대신 저장소 루트 경로를 지정합니다.

```
/plugin marketplace add https://github.com/leecatinc/doitqa-plugin
/plugin install doitqa@doitqa
```

플러그인은 `https://doitqa.leecat.co.kr/mcp`에 연결합니다. 다른 DoItQA 서버를 쓰면 Claude Code를 실행하기 전에 환경 변수 `DOITQA_MCP_URL`에 그 서버의 MCP 주소(`<서버 주소>/mcp`)를 설정합니다.

현재 세션에 적용하려면 `/reload-plugins`를 실행하거나 새 세션을 시작합니다.

## 로그인

1. DoItQA 도구를 처음 쓰거나 `/mcp`에서 `doitqa`를 골라 인증을 시작하면 브라우저가 열립니다.
2. DoItQA에 로그인하고 "이 LLM에 내 DoItQA 접근을 허용" 동의 화면에서 허용합니다. 허용하지 않으면 연결되지 않습니다.
3. Claude Code로 돌아와 연결 상태를 확인합니다.

## 할 수 있는 일

- 읽기: 내 프로젝트, 보드, 태스크, 문서, 댓글, 태스크 첨부 파일(로그 포함)
- 쓰기: 태스크 만들기, 태스크 상태 바꾸기, 태스크 담당자 바꾸기, 태스크와 문서에 댓글 쓰기

이 밖의 쓰기는 할 수 없습니다. 연결한 사용자의 권한 안에서만 읽고 씁니다.

## 연결 끊기

DoItQA 웹의 내 설정 → LLM 연결 탭에서 연결을 끊습니다. 끊은 뒤에는 그 연결로 읽거나 쓸 수 없고, 다시 쓰려면 브라우저 로그인을 다시 합니다. 플러그인을 지우려면 `/plugin uninstall doitqa@doitqa`를 실행합니다.

## 다른 MCP 클라이언트

설치 안내 페이지(`<서버 주소>/mcp/install`)에 Codex와 그 밖의 도구의 연결 방법이 있습니다.

플러그인에는 토큰, 비밀번호, 계정 정보가 들어 있지 않습니다.
