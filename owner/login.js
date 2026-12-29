const form=document.querySelector('#login'), password=form.elements.password;
const message=document.querySelector('#message'), btn=form.querySelector('.primary');
document.querySelector('#show').onclick=e=>{
  password.type=password.type==='text'?'password':'text';
  e.currentTarget.textContent=password.type==='text'?'隐藏':'显示';
};
form.onsubmit=async e=>{
  e.preventDefault();
  if(btn.disabled)return;
  btn.disabled=true;
  btn.textContent='正在登录…';
  message.textContent='';
  try{
    const res=await fetch('/admin/login',{method:'POST',redirect:'error',
      headers:{'X-Owner-Request':'1','Content-Type':'application/json'},
      body:JSON.stringify({password:password.value,remember:form.querySelector('#remember').checked})});
    if(res.ok){password.value='';location.replace('/admin');return}
    message.textContent=(await res.json()).error||'登录失败';
    password.select();
  }catch{message.textContent='网络异常，请稍后再试'}
  btn.disabled=false;
  btn.textContent='登录站主中心';
};
