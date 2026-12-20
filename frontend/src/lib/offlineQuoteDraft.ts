// One transient manual draft per tab. Never store quotes, auth material or evidence.
let draft: {key:string; input:string; until:number}|undefined;
let timer: ReturnType<typeof setTimeout>|undefined;

export function clearOfflineQuoteDraft(){
  clearTimeout(timer);
  draft=undefined;
}
export function rememberOfflineQuote(key:string,input:string){
  clearOfflineQuoteDraft();
  if(!input) return;
  draft={key,input,until:Date.now()+120_000};
  timer=setTimeout(clearOfflineQuoteDraft,120_000);
}
export function readOfflineQuote(key:string){
  return draft?.key===key && Date.now()<draft.until ? draft.input : '';
}
