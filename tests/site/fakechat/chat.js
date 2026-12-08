// FakeWebChat: mimics a web LLM chat (input, send, stop-while-streaming, streamed answer, code block).
(function () {
  const q = new URLSearchParams(location.search);
  const $ = (id) => document.getElementById(id);
  const input = $('chat-input');
  const isCE = input.isContentEditable;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const captchaMs = +q.get('captcha_ms') || 0;
  if (captchaMs) {
    $('captcha').style.display = 'block';
    setTimeout(() => { $('captcha').style.display = 'none'; }, captchaMs);
  }
  // accounts: no 'fake_user' in localStorage -> guest page with a "Войти" button that opens a login form
  if ($('signin')) {
    if (!localStorage.getItem('fake_user')) $('signin').style.display = 'inline-block';
    $('signin').onclick = () => { $('login-form').style.display = 'block'; };
  }
  const getText = () => (isCE ? input.innerText : input.value);
  const clear = () => { if (isCE) input.innerHTML = ''; else input.value = ''; };
  let busy = false;
  // ?deaf_ms=N: sends are silently ignored for N ms after load (like an app that is not hydrated yet)
  const deafUntil = Date.now() + (+q.get('deaf_ms') || 0);

  async function send() {
    const text = getText().trim();
    if (!text || busy || Date.now() < deafUntil) return;
    busy = true;
    clear();
    const u = document.createElement('div');
    u.className = 'msg user';
    u.textContent = text;
    $('log').appendChild(u);
    $('stop').style.display = 'inline-block';
    const r = await fetch('/reply', { method: 'POST', headers: { 'content-type': 'text/plain; charset=utf-8' }, body: text });
    const reply = await r.text();
    await sleep(+q.get('think_ms') || 300);  // "thinking": stop visible, no answer element yet
    const a = document.createElement('div');
    a.className = 'msg assistant';
    const md = document.createElement('div');
    md.className = 'md';
    a.appendChild(md);
    $('log').appendChild(a);
    const n = 6;
    for (let i = 1; i <= n; i++) {
      md.textContent = reply.slice(0, Math.ceil((reply.length * i) / n));
      await sleep(200);
    }
    const m = reply.match(/```(?:json)?\s*([\s\S]*?)```/);
    if (m) {
      md.textContent = '';
      md.appendChild(document.createTextNode('Here is the JSON:'));
      const pre = document.createElement('pre');
      pre.textContent = m[1];
      md.appendChild(pre);
    }
    $('stop').style.display = 'none';
    $('chat-count').textContent = String(+$('chat-count').textContent + 1);
    busy = false;
  }

  $('send').addEventListener('click', send);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
  });
  if (isCE) {
    input.addEventListener('paste', (e) => {
      e.preventDefault();
      document.execCommand('insertText', false, e.clipboardData.getData('text/plain'));
    });
  }
})();
