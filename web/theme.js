// 在页面绘制前应用主题，避免闪烁。主题只保存在本浏览器（localStorage），不涉及服务器配置。
(function () {
  var themes = ['light', 'dark', 'cute-day', 'cute-night'], t = null;
  try { t = localStorage.getItem('ups-theme'); } catch (e) {}
  if (themes.indexOf(t) < 0) {
    t = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  document.documentElement.setAttribute('data-theme', t);
})();
