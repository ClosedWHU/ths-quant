"""触发 upass 登录滑块，抓 DOM + 背景图 + 拼图块，离线验证缺口检测器。

只抓不提交。跑一次就会让账号过一次风控，别反复跑。
"""
import base64
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from thsquant.config import load_settings
from thsquant.session.browser import UPASS, BrowserSession, LOGIN_URL, _visible
from thsquant.session.slider import detect

OUT = Path("var/captcha_capture")
OUT.mkdir(parents=True, exist_ok=True)

JS_MODAL = r"""
() => {
  // 找到包含"安全验证"文案的弹窗根节点
  const all = Array.from(document.querySelectorAll('div'));
  let root = null;
  for (const el of all) {
    const t = (el.textContent || '');
    if (t.includes('安全验证') && el.querySelectorAll('img').length >= 1) {
      root = el;
      break;
    }
  }
  if (!root) return { found: false };
  const imgs = Array.from(root.querySelectorAll('img')).map(im => {
    const r = im.getBoundingClientRect();
    return {
      srcLen: (im.src || '').length,
      srcHead: (im.src || '').slice(0, 60),
      isData: (im.src || '').startsWith('data:'),
      w: Math.round(r.width), h: Math.round(r.height),
      x: Math.round(r.x), y: Math.round(r.y),
      nw: im.naturalWidth, nh: im.naturalHeight,
      cls: (im.className || '').toString().slice(0, 60),
      id: im.id || '',
      style: (im.getAttribute('style') || '').slice(0, 120),
    };
  });
  const canvases = Array.from(root.querySelectorAll('canvas')).map(c => {
    const r = c.getBoundingClientRect();
    return { w: Math.round(r.width), h: Math.round(r.height), x: Math.round(r.x), y: Math.round(r.y),
             cls: (c.className || '').toString().slice(0, 60), id: c.id || '' };
  });
  // 滑块手柄：找弹窗里可拖的小方块
  const handles = [];
  root.querySelectorAll('div,span,button,a,i').forEach(el => {
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.width > 90 || r.height < 8 || r.height > 90) return;
    const cls = (el.className || '').toString();
    const txt = (el.textContent || '').trim();
    if (/handle|btn|drag|slide|arrow|icon|→|»/.test(cls + txt)) {
      handles.push({ tag: el.tagName.toLowerCase(), cls: cls.slice(0, 70), id: el.id || '',
                     txt: txt.slice(0, 6), x: Math.round(r.x), y: Math.round(r.y),
                     w: Math.round(r.width), h: Math.round(r.height) });
    }
  });
  return { found: true, rootCls: (root.className || '').toString().slice(0, 90),
           imgs, canvases, handles, html: root.outerHTML.slice(0, 4000) };
}
"""

s = load_settings()
with BrowserSession(profile_dir=s.profile_dir, headless=True) as bs:
    page = bs.page
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    bs._switch_to_account_tab(page)
    page.fill(UPASS["uname"], s.username)
    page.fill(UPASS["passwd"], s.password)
    page.wait_for_timeout(400)
    page.click(UPASS["submit"])
    logger.info("已提交，等待滑块弹出…")

    info = None
    for _ in range(30):
        page.wait_for_timeout(500)
        info = page.evaluate(JS_MODAL)
        if info and info.get("found"):
            break
    if not info or not info.get("found"):
        logger.error("未找到安全验证弹窗")
        bs._shot(page, "nocaptcha")
        raise SystemExit(1)

    logger.info("弹窗 rootCls={!r}", info["rootCls"])
    logger.info("--- img ---")
    for i, im in enumerate(info["imgs"]):
        logger.info("  [{}] data={} {}x{} (natural {}x{}) at ({},{}) cls={!r} id={!r} style={!r}",
                    i, im["isData"], im["w"], im["h"], im["nw"], im["nh"],
                    im["x"], im["y"], im["cls"], im["id"], im["style"])
        logger.info("      srcHead={}", im["srcHead"])
    logger.info("--- canvas ---")
    for c in info["canvases"]:
        logger.info("  {}x{} at ({},{}) cls={!r} id={!r}", c["w"], c["h"], c["x"], c["y"], c["cls"], c["id"])
    logger.info("--- 手柄候选 ---")
    for h in info["handles"]:
        logger.info("  {tag:<7} cls={cls:<40} id={id:<14} txt={txt!r} box=({x},{y},{w},{h})", **h)

    (OUT / "modal.html").write_text(info["html"], encoding="utf-8")
    logger.info("modal.html -> {}", OUT / "modal.html")

    # 逐个 img 存盘 + 跑检测器。
    # 图在 captcha.10jqka.com.cn/getImg，直接 urllib 会 403（要会话 cookie），
    # 必须走浏览器上下文的请求通道（共享 cookie jar）。
    imgs = page.evaluate(r"""
    () => {
      const all = Array.from(document.querySelectorAll('div'));
      let root = null;
      for (const el of all) {
        if ((el.textContent || '').includes('安全验证') && el.querySelectorAll('img').length >= 1) { root = el; break; }
      }
      if (!root) return [];
      return Array.from(root.querySelectorAll('img')).map(im => ({
        src: im.src, nw: im.naturalWidth, nh: im.naturalHeight,
        w: Math.round(im.getBoundingClientRect().width),
        h: Math.round(im.getBoundingClientRect().height),
        id: im.id || '',
      }));
    }
    """)
    saved = []
    api = bs._browser.request  # APIRequestContext，共享 context 的 cookie
    for i, im in enumerate(imgs):
        src = im["src"]
        if not src:
            continue
        if src.startswith("data:"):
            raw = base64.b64decode(src.split(",", 1)[1])
        else:
            resp = api.get(src)
            if resp.status != 200:
                logger.error("拉图失败 {} http={}", src[:80], resp.status)
                continue
            raw = resp.body()
        p = OUT / f"img{i}_{im['id'] or 'x'}_{im['nw']}x{im['nh']}.png"
        p.write_bytes(raw)
        saved.append((p, im))
        logger.info("saved {} ({}B, natural {}x{}, display {}x{})", p.name, len(raw),
                    im["nw"], im["nh"], im["w"], im["h"])

    bs._shot(page, "captcha-modal")

    # 离线跑检测器：假设 img0=背景 img1=拼图（按尺寸大的当背景）
    if len(saved) >= 2:
        import numpy as np
        from PIL import Image
        (p0, m0), (p1, m1) = saved[0], saved[1]
        bg_p, piece_p = (p0, p1) if m0["nw"] >= m1["nw"] else (p1, p0)
        logger.info("背景={} 拼图={}", bg_p.name, piece_p.name)
        gap = detect(bg_p.read_bytes(), piece_p.read_bytes())
        if gap is None:
            logger.error("detect 返回 None")
        else:
            logger.info("detect: {}", gap.diagnostics())
            logger.info("drag(natural) = {:.1f}px", gap.to_drag_distance())
    logger.info("CAPTURE DONE")
