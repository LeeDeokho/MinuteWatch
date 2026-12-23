// Exercise the bundled dashboard in WebKit without starting a worker or reading the ledger.
import AppKit
import WebKit

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
let page = CommandLine.arguments.dropFirst().first ?? "paper.html"
let html = try String(contentsOfFile: page, encoding: .utf8)
let config = WKWebViewConfiguration()
config.websiteDataStore = .nonPersistent()
config.userContentController.addUserScript(WKUserScript(
    source: "window.minuteWatchDesktop=true; window.fetch=()=>{throw Error('unexpected fetch')}",
    injectionTime: .atDocumentStart, forMainFrameOnly: true))
let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 640, height: 400), configuration: config)

let checks = #"""
(() => {
  const check = (pass, label) => { if(!pass) throw Error(label) }
  const base = {seed:500000,equity:500000,cash:500000,realized:0,start:1,last:1,updated:1,
    end:'2027-02-20',mode:'run',events:[],usage:{},closed:0,wins:0,status:'test',
    limits:{KR:0,US:4},protection:{threshold:15}}
  const tab = id => document.querySelector('nav [data-view="'+id+'"]')
  const has = (id,part) => $(id).textContent.includes(part)
  const fits = el => el.scrollWidth <= el.clientWidth
  render(base)
  check($('strategy').hidden, 'initial view')
  tab('strategy').click()
  check(!$('strategy').hidden && $('home').hidden && tab('strategy').getAttribute('aria-pressed')==='true','navigation')
  check(fits($('strategy')) && fits(document.querySelector('nav')), 'window minimum width')
  check(has('strategyState','현금 보유') && has('strategyState','500,000원'), 'cash')
  check(has('strategyBudget','한국 0회') && has('strategyBudget','미국 4회') && has('strategyGuard','15%'), 'settings')
  const details = document.querySelector('#strategy details')
  details.querySelector('summary').click()
  const asset = {symbol:'ABCD',name:'예시',market:'US',limit:'103.25',entry:'101',stop:'99',target:'120',qty:0}
  render({...base,asset})
  check(details.open && has('strategyState','매수 대기') && has('planLimit','$103.25'), 'pending')
  render({...base,asset:{...asset,qty:2}})
  check(has('strategyState','보유 중') && has('planLimit','$103.25') && has('planStop','$99.00') &&
        has('planTarget','$120.00'), 'limit vs. fill')
  render({...base,asset:{...asset,market:'KR',limit:'10000',stop:'9500',target:'11000',qty:1,exit_at:3}})
  check(has('strategyState','매도 대기') && has('planStop','9,500원') && fits($('strategy')), 'exit')
  render({...base,limits:null,protection:{threshold:null},mode:'paused'})
  check(has('strategyBudget','조사 중단') && has('strategyGuard','확인할 수 없어'), 'invalid settings')
  check(['planLimit','planStop','planTarget'].every(id=>!$(id).textContent), 'stale prices')
  render({...base,mode:'report',limits:undefined,protection:undefined})
  check(has('strategyBudget','시장별 하루 최대') && !$('strategyGuard').textContent,'no live settings')
  render({...base,mode:'demo'})
  check(has('strategyBudget','GPT 사용 없음'),'demo')
  tab('home').click()
  check(!$('home').hidden && $('strategy').hidden, 'return to portfolio')
  return true
})()
"""#

final class TestPage: NSObject, WKNavigationDelegate {
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        webView.evaluateJavaScript(checks) { result, error in
            if let error = error as NSError? { print(error.userInfo); exit(1) }
            guard result as? Bool == true else { exit(1) }
            print("PASS · WebKit strategy, navigation, settings, position updates and demo")
            exit(0)
        }
    }
}
let delegate = TestPage()
web.navigationDelegate = delegate
web.loadHTMLString(html, baseURL: nil)
DispatchQueue.main.asyncAfter(deadline: .now() + 15) { print("WebKit timed out"); exit(1) }
app.run()
