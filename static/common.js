const $=s=>document.querySelector(s), app=$('#app'), panel=$('#panel')
const icons={pin:'M20 10Q20 15 12 22Q4 15 4 10A8 8 0 1 1 20 10 M15 10A3 3 0 1 1 9 10A3 3 0 1 1 15 10',bell:'M3 17H21L19 14V9A7 7 0 0 0 5 9V14ZM10 21Q12 23 14 21',search:'M18 10A8 8 0 1 1 2 10A8 8 0 1 1 18 10M16 16L22 22',x:'M6 6L18 18M6 18L18 6',heart:'M12 21L3 12C-3 4 7 0 12 7C17 0 27 4 21 12Z',filter:'M3 7H8M12 7H21M3 17H13M17 17H21M12 7a2 2 0 1 1-4 0a2 2 0 1 1 4 0M17 17a2 2 0 1 1-4 0a2 2 0 1 1 4 0'}
const icon=k=>'<svg width="20" height="20" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="'+icons[k]+'"/></svg>'
$('.city').insertAdjacentHTML('afterbegin',icon('pin'))
