# DoItQA 플러그인

[DoItQA](https://doitqa.com)를 Claude Code에서 쓰게 해 주는 플러그인입니다. DoItQA MCP 연결과 사용 안내(스킬)를 함께 설치합니다. API 키는 쓰지 않고, 브라우저에서 로그인해 연결합니다.

## 설치

Claude Code에 "DoItQA 설치해줘"라고 하면 Claude가 아래 두 명령을 직접 실행하고 연결까지 안내합니다.

```
claude plugin marketplace add https://github.com/leecatinc/doitqa-plugin
claude plugin install doitqa@doitqa
```

설치한 뒤 "DoItQA 연결해줘"라고 하면 연결 링크가 나옵니다. 그 링크를 브라우저에서 열어 DoItQA에 로그인하고 "연결 허용"을 누르면 끝납니다.

## 할 수 있는 일

- 읽기: 내 프로젝트, 보드, 태스크, 문서, 댓글, 첨부 파일, 테스트 시나리오, AI 참고 문서
- 쓰기: 태스크 만들기와 상태·담당자 바꾸기, 문서 만들기·고치기, 태스크·테스트 케이스 본문 고치기, 댓글 쓰기, 테스트 시나리오·회차·결과 기록, AI 참고 문서 쓰기
- 본문과 댓글에 이미지를 글 사이에 넣고, 본문에 파일을 올립니다(0.6.0부터).

태스크 처리를 맡기면, Claude는 시작하기 전에 맡은 태스크를 모두 읽고 물어볼 것과 정해야 할 것을 추천안과 함께 한 번에 묻습니다. 모두 정해진 뒤에 작업을 시작합니다(0.7.0부터).

연결한 사용자의 권한 안에서만 읽고 씁니다. 자세한 내용은 [플러그인 안내](plugins/doitqa/README.md)에 있습니다.

## 저장소 구성

이 저장소는 Claude Code 플러그인 마켓플레이스 형식입니다.

- `.claude-plugin/marketplace.json`: 마켓플레이스 정보. 설치 명령이 이 파일을 읽습니다.
- `plugins/doitqa/`: 플러그인 본체(MCP 연결 설정, 스킬, 연결 스크립트)

다른 MCP 클라이언트(Codex 등)의 연결 방법은 https://doitqa.com/mcp/install 에 있습니다.
