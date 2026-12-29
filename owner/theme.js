// 在样式表前执行，先确定配色，再绘制登录页或面板。
(()=>{
  const key='rank-owner-theme', siteKey='qimai-theme';
  const root=document.documentElement, system=matchMedia('(prefers-color-scheme: dark)');
  let override;
  function saved(name){
    try{
      const value=localStorage.getItem(name);
      if(value==='light'||value==='dark')return value;
    }catch{}
  }
  function apply(){
    const theme=override||saved(key)||saved(siteKey)||(system.matches?'dark':'light');
    root.dataset.theme=theme;
    const button=document.getElementById('theme');
    if(!button)return;
    const dark=theme==='dark';
    button.setAttribute('aria-pressed',String(dark));
    button.title=dark?'切换到浅色模式':'切换到深色模式';
    button.querySelector('span').textContent=dark?'浅色模式':'深色模式';
  }
  apply();
  document.addEventListener('DOMContentLoaded',()=>{
    apply();
    document.getElementById('theme').onclick=()=>{
      override=root.dataset.theme==='dark'?'light':'dark';
      try{localStorage.setItem(key,override)}catch{}
      apply();
    };
  });
  system.addEventListener('change',apply);
  window.addEventListener('storage',e=>{
    if(e.key===key||e.key===null)override=undefined;
    if(e.key===key||e.key===siteKey||e.key===null)apply();
  });
})();
