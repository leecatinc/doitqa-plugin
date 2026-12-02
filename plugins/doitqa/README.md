# DoItQA 플러그인 (Claude Code)

Claude Code용 플러그인입니다. DoItQA 원격 MCP 연결과 사용 스킬을 함께 설치합니다. API 키는 쓰지 않고, 링크로 연결합니다.

## 설치

Claude Code 안에서 아래 두 명령을 차례로 실행합니다.

```
/plugin marketplace add https://github.com/leecatinc/doitqa-plugin
/plugin install doitqa@doitqa
```

플러그인은 `https://doitqa.com/mcp`에 연결합니다. 다른 DoItQA 서버를 쓰면 Claude Code를 실행하기 전에 환경 변수 `DOITQA_MCP_URL`에 그 서버의 MCP 주소(`<서버 주소>/mcp`)를 설정합니다. 연결 스크립트는 `python3`로 돌아갑니다.

## 연결 (링크로 연결)

1. Claude Code에 "DoItQA 연결해줘"라고 합니다. DoItQA 도구를 처음 쓸 때도 같은 안내가 나옵니다.
2. Claude가 연결 링크를 보여 줍니다. 그 링크를 아무 기기의 브라우저에서 열고 DoItQA에 로그인한 뒤 "연결 허용"을 누릅니다. Claude Code가 돌아가는 컴퓨터와 다른 기기여도 됩니다.
3. 허용하면 Claude가 알아서 연결을 마칩니다. 자동으로 끝나지 않으면 브라우저에 보이는 인증번호를 Claude에 붙여 넣으세요.

링크는 10분 동안 쓸 수 있습니다. `/mcp`에서 따로 인증할 필요는 없습니다. 연결 정보는 그 컴퓨터의 `~/.config/doitqa`에 저장되고, 토큰은 자동으로 다시 받습니다. 다시 로그인해야 할 때만 Claude가 새 링크를 안내합니다.

## 연결 끊기

DoItQA 웹의 내 설정 → LLM 연결 탭에서 연결을 끊습니다. 끊은 뒤에는 그 연결로 읽거나 쓸 수 없고, 다시 쓰려면 다시 연결합니다. 플러그인을 지우려면 `/plugin uninstall doitqa@doitqa`를 실행합니다.

## 다른 도구

설치 안내 페이지(`<서버 주소>/mcp/install`)에 Codex와 그 밖의 도구의 연결 방법이 있습니다.
