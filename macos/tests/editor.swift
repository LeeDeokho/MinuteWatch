import AppKit
import WebKit

// Real WebKit message bridge and Python settings helper, with a disposable HOME.
let checks = #"""
const check=(test,why)=>{if(!test)throw Error(why+' '+$('planMessage').textContent+' '+$('strategyInfo').textContent)}
const waitFor=async(test,why)=>{
 for(let i=0;i<150;i++){
  if(test())return
  await new Promise(resolve=>setTimeout(resolve,25))
 }
 check(false,why)
}
const hit=label=>{
 const btn=[...$('planButtons').children].find(x=>x.textContent===label)
 check(btn&&!btn.disabled,label);btn.click()
}
const snapshot={seed:500000,equity:500000,cash:500000,realized:0,start:1,last:1,updated:1,
 end:'2027-02-20',mode:'run',events:[],usage:{},closed:0,wins:0,status:'정규장 또는 다음 조사 차례 대기',
 limits:{KR:6,US:6},protection:{threshold:10},nextResearch:{KR:'12/23 09:00 이후 · 정규장 대기',US:'12/23 03:07 이후 · 조사 간격 대기'}}
render(snapshot)
document.querySelector('[data-view="strategy"]').click()
await waitFor(()=>window.strategyEditor?.current(),'read')
const base=strategyEditor.current()
check(base.id==='base'&&$('planName').textContent==='기본 전략 v1.0','base')
const open=async id=>{
 $(id).click()
 await waitFor(()=>$('planDialog').open,'open')
}
await open('editStrategy')
const form=$('planForm')
check(!form.hidden,'edit')
const fits=()=>document.querySelector('#planBody').scrollWidth<=document.querySelector('#planBody').clientWidth
check(fits(),'narrow layout')
check(form.elements.slots.value==='1','default position count')
form.elements.slots.value=3
$('draftName').value='테스트 전략'
$('draftGuide').value='현금흐름 우선 <b>HTML</b>'
form.elements.allocation.value=50
form.elements.stopMin.value=7
form.elements.stopMax.value=3
hit('저장 전 비교')
check(!$('planMessage').hidden&&!form.hidden,'validation')
form.elements.stopMin.value=2
render(snapshot)
check(form.elements.allocation.value==='50','lost draft after refresh')
hit('저장 전 비교')
check(!$('compareGrid').querySelector('span b')&&fits(),'comparison')
hit('전략 저장')
await waitFor(()=>$('planVersion').value==='s1','copy')
check(strategyEditor.current().id==='base','save must not apply')
hit('새 버전 편집')
check(form.elements.slots.value==='3','saved position count')
form.elements.allocation.value=40
hit('저장 전 비교');hit('전략 저장')
await waitFor(()=>$('planVersion').value==='s2','new version')
check($('planVersion').options.length===2,'history')
$('planVersion').value='s1'
$('planVersion').dispatchEvent(new Event('change'))
render({...snapshot,lockedStrategy:base})
hit('적용 전 비교');hit('다음 신규 조사부터 적용')
await waitFor(()=>!$('planDialog').open,'apply')
check($('planName').textContent==='기본 전략 v1.0'&&$('strategyInfo').textContent.includes('테스트 전략 v1.0'),'pin')
render(snapshot)
check($('planName').textContent==='테스트 전략 v1.0'&&$('capitalRule').textContent.includes('50%'),'effective')
check($('guideText').textContent.includes('<b>HTML</b>')&&!$('guideText').children.length,'guidance')
await open('manageStrategies')
const pick=id=>{$('planFamily').value=id;$('planFamily').dispatchEvent(new Event('change'))}
pick('base');hit('적용 전 비교');hit('다음 신규 조사부터 적용')
await waitFor(()=>!$('planDialog').open,'restore base')
await open('manageStrategies')
pick('s1');hit('전략 보관');hit('보관함으로 이동')
await waitFor(()=>$('planFamily').options.length===1,'archive')
$('planArchiveList').click();hit('전략 복원')
await waitFor(()=>$('planFamily').options.length===2,'restore')
check(strategyEditor.current().id==='base','unexpected selection')
hit('비교 운용')
hit('비교 시작')
await waitFor(()=>!$('planDialog').open,'start parallel')
check(strategyEditor.parallel().s2 && !$('parallel').hidden,'parallel setting')
const other={...snapshot,id:'s2',strategy:{...base,id:'s2',name:'테스트 전략',version:'1.1'},
 enabled:true,budget:200000,cash:510000,equity:510000,realized:10000,closed:1,performance:{win:100,drawdown:-3}}
const multi={...snapshot,strategy:base,comparisons:[other],stats:{attempts:[{participants:2}],performance:{win:null}}}
render(multi)
check($('portfolioList').children.length===2&&$('poolSharing').textContent.includes('1회'),'comparison count')
$('portfolioList').children[1].click()
check($('compareName').textContent.includes('테스트 전략')&&$('metricsLine').textContent.includes('510,000원'),'select independent balance')
render(multi)
check($('compareName').textContent.includes('테스트 전략'),'selection lost')
await open('compareSettings')
hit('비교 중지');hit('신규 조사 중지')
await waitFor(()=>!$('planDialog').open,'retire')
check(strategyEditor.parallel().s2===false,'retire setting')
await open('compareSettings')
hit('비교 재개');hit('기존 장부로 재개')
await waitFor(()=>!$('planDialog').open,'resume')
check(strategyEditor.parallel().s2 && strategyEditor.current().id==='base','main selection changed')
document.querySelector('[data-view="review"]').click()
render({...multi,reviews:[{name:'예시',track:'sample',symbol:'SAM',at:123,plan:'기본 전략 v1.0',action:'관망',
  kind:'관망',book:'main',outcome:'대기',math:{status:'계산 일치'},reason:'자료 <b>확인</b>',evidence:{
  proof:{status:'원문 미확인'},at:123,statement:{name:'예시',unit:'억원',periods:['2025'],rows:[{title:'매출액',values:['1234']}]}}}]})
check($('statementRows').textContent.includes('1,234')&&$('mathStatus').textContent==='계산 일치'&&!$('reviewText').querySelector('b'),'annual evidence')
$('reviewAction').value='매도'
$('reviewAction').dispatchEvent(new Event('change'))
check(!$('reviewEmpty').hidden&&$('reviewDetail').hidden,'filter')
document.querySelector('[data-view="backtest"]').click()
showHistory({symbol:'ABC',start:'2025-01-01',end:'2025-06-01',signal:'dip',sessions:100,market:'US',
 results:[{plan:'테스트 전략',curve:[500000,511000],cash:511000,rate:2.2,drawdown:-3,wins:1,
 trades:[{start:'2025-03-01',end:'2025-03-07',qty:1,reason:'익절',entry:30,exit:38,net:11000}]}]})
check($('historyRows').querySelector('svg')&&$('historyTrades').textContent.includes('11,000원'),'backtest detail')
check(document.querySelector('main').scrollWidth<=document.querySelector('main').clientWidth,'mobile width')
return true
"""#

@main final class EditorTest: NSObject, WKNavigationDelegate {
    static func main() throws {
        let app=NSApplication.shared
        app.setActivationPolicy(.prohibited)
        let dir=URL(fileURLWithPath:CommandLine.arguments[1])
        let home=FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at:home,withIntermediateDirectories:false)
        defer { try? FileManager.default.removeItem(at:home) }
        let config=WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController.addScriptMessageHandler(StrategyBridge(resources:dir,home:home), contentWorld:.page,name:"strategies")
        config.userContentController.addUserScript(WKUserScript(source:"window.minuteWatchDesktop=true",
            injectionTime:.atDocumentStart,forMainFrameOnly:true))
        let web=WKWebView(frame:NSRect(x:0,y:0,width:640,height:420),configuration:config)
        let delegate=EditorTest()
        web.navigationDelegate=delegate
        let html=try String(contentsOf:dir.appendingPathComponent("paper.html"),encoding:.utf8)
        let editor=try String(contentsOf:dir.appendingPathComponent("StrategyEditor.html"),encoding:.utf8)
        web.loadHTMLString(html.replacingOccurrences(of:"<!-- desktop-strategies -->",with:editor),baseURL:nil)
        let deadline=Date().addingTimeInterval(25)
        withExtendedLifetime(web) {
            while delegate.passed == nil && Date() < deadline {
                RunLoop.main.run(until:Date().addingTimeInterval(0.05))
            }
        }
        if delegate.passed == nil { print("Editor test timed out") }
        guard delegate.passed == true else { try? FileManager.default.removeItem(at:home);exit(1) }
        print("PASS · WebKit, local Python bridge, save, compare, version switch, archive and restore")
    }
    var passed: Bool?
    func webView(_ webView:WKWebView,didFinish navigation:WKNavigation!){
        webView.callAsyncJavaScript(checks,arguments:[:],in:nil,in:.page) { result in
            switch result {
            case .success(let valid): self.passed=valid as? Bool == true
            case .failure(let error): print((error as NSError).userInfo); self.passed=false
            }
        }
    }
}
