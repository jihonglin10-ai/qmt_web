/* ==========================================================================
   QuantPulse — 登录 / 注册（全屏覆盖层，不占路由）
   ========================================================================== */
import { API, el, session, toastErr } from '../core.js';

let authCfg = { allow_register: true, allow_guest: true };

export async function loadAuthConfig() {
  try { authCfg = await API.get('/auth/config'); } catch { /* 用默认值 */ }
  return authCfg;
}

/**
 * 渲染登录页并返回 Promise —— resolve 时用户已登录。
 * 用 Promise 的好处：调用方 `await showLogin()` 后接着渲染主界面，
 * 不用在别处散落「登录成功后再干什么」的回调。
 */
export function showLogin() {
  return new Promise(resolve => {
    const overlay = el('div', { class: 'auth-gate' });
    let mode = 'login';                  // login | register
    let busy = false;

    const errBox = el('div', { class: 'auth-err', style: { display: 'none' } });

    const uInput = el('input', {
      type: 'text', placeholder: '用户名', autocomplete: 'username',
      maxlength: '32',
    });
    const pInput = el('input', {
      type: 'password', placeholder: '密码（至少 8 位，含字母和数字）',
      autocomplete: 'current-password', maxlength: '128',
    });
    const p2Input = el('input', {
      type: 'password', placeholder: '再输入一次密码', autocomplete: 'new-password',
      maxlength: '128',
    });
    const eInput = el('input', {
      type: 'email', placeholder: '邮箱（选填，便于找回）', autocomplete: 'email',
      maxlength: '120',
    });

    const p2Field = el('div', { class: 'auth-field', style: { display: 'none' } }, p2Input);
    const eField = el('div', { class: 'auth-field', style: { display: 'none' } }, eInput);

    const submitBtn = el('button', { class: 'btn mg auth-submit', type: 'submit' });

    const switchLine = el('div', { class: 'auth-switch' });

    const tabLogin = el('button', { class: 'auth-tab active', type: 'button', text: '登录' });
    const tabReg = el('button', { class: 'auth-tab', type: 'button', text: '注册' });
    const tabWrap = el('div', { class: 'auth-tabs' }, tabLogin, tabReg);
    if (!authCfg.allow_register) tabWrap.style.display = 'none';

    function setMode(m) {
      mode = m;
      tabLogin.classList.toggle('active', m === 'login');
      tabReg.classList.toggle('active', m === 'register');
      p2Field.style.display = m === 'register' ? '' : 'none';
      eField.style.display = m === 'register' ? '' : 'none';
      pInput.setAttribute('autocomplete', m === 'register' ? 'new-password' : 'current-password');
      submitBtn.textContent = m === 'login' ? '进入终端' : '创建账号';
      switchLine.innerHTML = '';
      switchLine.append(
        el('span', { text: m === 'login' ? '还没有账号？' : '已有账号？' }),
        el('a', {
          href: '#', text: m === 'login' ? '注册一个' : '去登录',
          onclick: ev => { ev.preventDefault(); setMode(m === 'login' ? 'register' : 'login'); },
        }));
      errBox.style.display = 'none';
      (m === 'login' ? uInput : uInput).focus();
    }

    function fail(msg) {
      errBox.textContent = msg;
      errBox.style.display = '';
    }

    async function submit(ev) {
      ev?.preventDefault();
      if (busy) return;
      const username = uInput.value.trim();
      const password = pInput.value;
      if (!username) return fail('请填写用户名');
      if (!password) return fail('请填写密码');
      if (mode === 'register') {
        if (password !== p2Input.value) return fail('两次输入的密码不一致');
        if (password.length < 8) return fail('密码至少 8 位');
        if (/^\d+$/.test(password) || /^[A-Za-z]+$/.test(password))
          return fail('密码需同时包含字母和数字');
      }

      busy = true;
      submitBtn.disabled = true;
      submitBtn.textContent = '验证中…';
      errBox.style.display = 'none';
      try {
        const user = mode === 'login'
          ? await session.login(username, password)
          : await session.register(username, password, eInput.value.trim());
        overlay.classList.add('out');
        setTimeout(() => overlay.remove(), 320);
        resolve(user);
      } catch (e) {
        fail(e.message || '操作失败');
        busy = false;
        submitBtn.disabled = false;
        submitBtn.textContent = mode === 'login' ? '进入终端' : '创建账号';
      }
    }

    tabLogin.addEventListener('click', () => setMode('login'));
    tabReg.addEventListener('click', () => setMode('register'));

    /* ---------------- 游客体验 ----------------
       不注册直接进：后端给一个一次性临时账号，功能与正式账号完全一致。
       界面上要说清两件事，否则用户会以为数据白做了：
         ① 数据到期会被清理（多少小时）
         ② 想留存就注册                */
    const guestBtn = el('button', {
      class: 'btn auth-guest', type: 'button',
      text: '⚡ 游客体验 · 无需注册',
    });
    const guestNote = el('div', { class: 'auth-guest-note faint' });

    async function guestEnter() {
      if (busy) return;
      busy = true;
      guestBtn.disabled = true;
      guestBtn.textContent = '正在开通…';
      errBox.style.display = 'none';
      try {
        const user = await session.guestLogin();
        overlay.classList.add('out');
        setTimeout(() => overlay.remove(), 320);
        resolve(user);
      } catch (e) {
        fail(e.message || '游客开通失败，请稍后重试或直接注册');
        busy = false;
        guestBtn.disabled = false;
        guestBtn.textContent = '⚡ 游客体验 · 无需注册';
      }
    }
    guestBtn.addEventListener('click', guestEnter);

    if (authCfg.allow_guest) {
      const ttl = authCfg.guest_ttl_hours || 12;
      const maxSym = authCfg.guest_max_symbols || 120;
      guestNote.innerHTML =
        `游客可直接使用全部功能，数据保留 <b>${ttl} 小时</b>后自动清除；` +
        `单次在线拉取上限 ${maxSym} 只。想长期保存请注册账号。`;
    } else {
      guestBtn.style.display = 'none';
      guestNote.style.display = 'none';
    }

    const form = el('form', { class: 'auth-form', onsubmit: submit },
      tabWrap,
      el('div', { class: 'auth-field' }, uInput),
      el('div', { class: 'auth-field' }, pInput),
      p2Field,
      eField,
      errBox,
      submitBtn,
      guestBtn,
      guestNote,
      switchLine,
    );

    overlay.append(
      el('div', { class: 'auth-grid' }),
      el('div', { class: 'auth-box' },
        el('div', { class: 'auth-brand' },
          el('div', { class: 'brand-mark big', text: 'QP' }),
          el('div', {},
            el('b', { text: 'QUANTPULSE' }),
            el('span', { text: 'quant research terminal' }))),
        el('div', { class: 'auth-tagline', html:
          '本地优先的量化研究台 · 你的数据不出本机<br>' +
          '<span class="faint">iQuant DAT 直读 / 因子 IC 检验 / 无未来函数回测</span>' }),
        form,
        el('div', { class: 'auth-foot faint', html:
          '账号数据存本机数据库；密码经 PBKDF2-SHA256（26 万轮）加盐哈希，' +
          '明文不落盘。同一实例内各账号的数据集、因子、回测、AI 配置互相隔离。' }),
      ),
    );

    document.body.append(overlay);
    setMode('login');
    setTimeout(() => uInput.focus(), 60);
  });
}