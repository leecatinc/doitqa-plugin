# DoItQA 미리보기용 HTML 만들기

DoItQA에서 바로 볼 HTML은 게시 전에 아래 검사를 마쳐야 합니다. 다운로드 전용 원본과 일반 웹페이지는 이 검사 대상에서 제외합니다. 사용자가 준 파일은 보존하고 [예제](template.html)를 복사하거나 별도 사본을 만들어 작업하세요.

## 첫 화면과 조작 만들기

- UTF-8로 저장한 단일 `.html` 또는 `.htm` 파일에 설명과 첫 장을 직접 넣으세요. 스크립트가 꺼져도 첫 화면에 핵심 내용이 보여야 합니다. 버튼만 있거나 빈 컨테이너로 시작하면 검사를 통과할 수 없습니다.
- 이미지는 PNG·JPEG·GIF·WebP의 base64 데이터를 `img src`에 넣고 설명을 덧붙이세요. 이미지에는 `max-width:100%`와 `height:auto`를 권합니다. 장면 전환은 버튼으로, 연속 움직임은 CSS 애니메이션과 클래스 변경으로 만드세요. 소리와 연속 영상이 중요하면 MP4, 인쇄와 페이지 넘김이 중요하면 PDF를 제안하세요.
- HTML 한도는 **50,000,000바이트**입니다. 기존 Base64 전송은 파일당 20MiB까지입니다. 큰 파일은 DoItQA 직접 업로드를 사용하세요.
- 실행기는 파싱한 인라인 `script` 본문과 `onclick` 값을 구분자 없이 합쳐 UTF-8 바이트 수를 셉니다. 한글과 주석도 포함합니다. 합계가 **512,000바이트**를 넘으면 정적 화면만 보입니다.
- QuickJS 힙은 16MiB, 스택은 256KiB입니다. 초기화와 클릭마다 실행 시간은 100ms, 화면 연결 함수 호출은 1,000회까지입니다. 긴 문자열을 스크립트로 조립하지 마세요.

## 지원 범위

제목·단락·목록·표·`section`·`div`·`span`·`img`·`button`·`style`을 우선 사용하세요. 지원 태그와 공통 속성은 [정적 검사기](static.cjs)의 `tags`와 `attrs`에서 확인할 수 있습니다. 내장 이미지의 `src`와 클릭용 `onclick`은 별도로 처리합니다. `title`과 `meta`는 화면에 나타나지 않습니다. `html`과 `body`의 속성은 유지되지 않으니 내부 요소에 스타일을 지정하세요.

스크립트에서는 `document.getElementById`나 단일 선택자를 받는 `document.querySelector`를 쓰세요. 클릭은 `onclick`이나 `addEventListener('click', ...)`로 연결합니다. `className`, `classList.add/remove/toggle`, `hidden`, `textContent`, `innerText`, `style.display`로 문구와 표시 상태를 바꾸세요. 예를 들어 다음 코드는 첫 장의 설명을 바꿉니다.

```html
<p id="caption">첫 장입니다.</p>
<button onclick="document.getElementById('caption').textContent='설명을 확인했습니다.'">확인</button>
```

SVG·canvas·input·select·오디오·동적 DOM 생성·`innerHTML`·타이머·`requestAnimationFrame`은 지원하지 않습니다. 외부 자원, 링크 탐색, 외부 통신, 파일·쿠키 접근을 사용하지 마세요. **원본을 브라우저에서 직접 열지 마세요.** 검사기는 네트워크를 끈 브라우저의 격리된 프레임에 검증된 실행기만 불러오고 HTML은 데이터로 전달합니다.

## 검사 준비

Node.js 22 이상과 npm이 있는 환경에서 이 폴더로 이동해 `node setup.cjs`를 실행하세요. 설치 도구는 버전이 고정된 모듈과 Chromium, `https://doitqa.com/attachment-frame.js`를 준비합니다. 설치할 때 검사 대상 파일이나 인증 정보를 전달하지 마세요. 기본 설치 위치는 사용자 홈의 `.doitqa/html` 아래입니다. 별도 설치 폴더는 `DOITQA_HTML_HOME`에, 이미 설치된 Chromium의 실행 파일 절대 경로는 `DOITQA_CHROMIUM`에 지정하세요.

배포 전에는 DoItQA 웹 빌드로 만든 실행 파일을 `node setup.cjs --runner /absolute/path/attachment-frame.js`로 설치할 수 있습니다. 의존성과 Chromium이 이미 있으면 `DOITQA_HTML_RUNNER`에 해당 파일 경로를 지정해 직접 검사할 수도 있습니다. 설치할 때와 검사할 때 모두 [고정한 SHA-256](env.cjs)과 대조합니다. 값이 다르면 호환성을 다시 검증하고 플러그인을 업데이트할 때까지 게시를 보류하세요.

## 게시 전 검사

```sh
node check.cjs template.html --steps '#child' '#next' '#play' '#play' '#play' '#previous' '#adult'
node check.cjs /absolute/path/guide.html
```

1. 390·768·1280px에서 스크립트를 뺀 첫 화면과 실제 실행기의 초기 화면을 확인합니다. 빈 화면, 이미지 누락, 가로 넘침, 정적 화면으로 전환된 상태(`limited`)가 없어야 합니다.
2. 기본 검사는 처음에 보이는 버튼을 순서대로 클릭합니다. 실제 사용 순서가 중요하면 `--steps` 뒤에 고유한 `#ID`, `.클래스` 또는 태그를 순서대로 지정하세요. 각 클릭으로 상태가 바뀌어야 합니다. 위 예제에서는 소아 선택 → 두 번째 장 → 재생 → 일시정지 → 같은 위치에서 이어 재생 → 첫 장 → 성인 선택을 확인합니다. 두 연령에서 모두 다음·이전과 재생 동작을 확인하세요. 자동 검사는 상태 변화를 감지합니다. 바뀐 장면과 문구가 예상과 일치하는지도 따로 대조하세요.
3. **종료 코드가 0이고 `ready=true`인 파일만** 게시하세요. 검사 결과의 `fileSha256`과 업로드할 파일의 SHA-256이 일치해야 합니다. 파일을 수정했으면 다시 검사하세요. 종료 코드 1은 호환 실패, 2는 미검증입니다. 환경이 제한되면 `node setup.cjs --static`과 `node check.cjs template.html --static`으로 정적 검사만 할 수 있습니다. 정적 검사만 통과한 상태에서는 게시하지 마세요.
4. 실패하면 파일명, 줄·열 또는 너비·클릭 순서, 원인, 현재 값과 한도, 수정 방법을 알리세요. 생성한 사본을 수정하고 같은 검사를 다시 실행하세요. 원문·인증값·개인정보를 외부 서비스나 로그에 남기지 마세요.

## 게시 후 확인

게시 권한과 대상이 명확할 때만 기존 업로드 절차를 따르세요. 저장한 글을 다시 읽어 첨부 ID와 본문 링크를 대조하고, 첨부를 교체했다면 이전 링크도 갱신하세요. 로그인한 DoItQA 뷰어에서 실제 첨부를 열어 같은 순서로 조작하고 예상 결과와 대조하세요. **업로드 성공, 로컬 실행기 검증, 로그인한 뷰어 검증**을 따로 보고하세요. 확인하지 못한 단계는 미검증으로 표시하세요. 팀 게시물을 임의로 회귀 테스트에 사용하지 마세요.
