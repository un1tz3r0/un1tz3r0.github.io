// Sets the theme before first paint (a plain script in <head>, so the CSP needs no 'unsafe-inline').
{
  const mq = matchMedia('(prefers-color-scheme: light)'), root = document.documentElement;
  let pinned = null;
  try { pinned = localStorage.getItem('theme'); } catch {}
  const apply = () => { root.dataset.theme = pinned ?? (mq.matches ? 'light' : 'dark'); };
  mq.addEventListener('change', apply);
  apply();
  window.toggleTheme = () => {
    const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
    pinned = next === (mq.matches ? 'light' : 'dark') ? null : next;
    try { pinned ? localStorage.setItem('theme', pinned) : localStorage.removeItem('theme'); } catch {}
    apply();
  };
}
