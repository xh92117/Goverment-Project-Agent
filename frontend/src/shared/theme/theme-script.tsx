export function ThemeScript() {
  const script = `
(function(){
  let theme='dark';
  try {
    if (localStorage.getItem('govdecl-theme') === 'light') theme='light';
  } catch {}
  document.documentElement.dataset.theme=theme;
  document.documentElement.classList.toggle('dark', theme === 'dark');
})();`;
  return (
    <script
      id="govdecl-theme-script"
      dangerouslySetInnerHTML={{ __html: script }}
    />
  );
}
