import json, sys
def r(x): return round(x*2)/2
WALL = ("radial-gradient(70% 90% at 92% 105%, #4C6EF5 0%, #2B3F8F 30%, #00000000 70%), "
        "radial-gradient(60% 70% at 8% -10%, #3A6C8F 0%, #00000000 65%), "
        "linear-gradient(160deg, #1A2232 0%, #0F131C 60%, #0B0D12 100%)")
GLASS = "linear-gradient(118deg, #FFFFFF17 0%, #FFFFFF08 38%, #FFFFFF00 38.5%)"
OFF = ("radial-gradient(120% 120% at 50% 40%, #1A1C20 0%, #0C0D0F 70%), "
       "linear-gradient(150deg, #1F2125 0%, #0D0E10 100%)")
DOTS = ["#FF5F57", "#FEBC2E", "#28C840"]

def window(x, y, w, h, s, kind, name):
    tb = max(3, r(h*0.14)); d = max(1, r(s*0.018)); rad = max(1.5, r(s*0.022)); ds = max(1.5, r(tb*0.4))
    dots = "".join(f'<div style="width:{ds}px;height:{ds}px;border-radius:50%;background:{c};flex-shrink:0"></div>' for c in DOTS)
    pad = max(1.5, r(tb*0.35))
    title = (f'<div layer-name="Titlebar" style="height:{tb}px;display:flex;align-items:center;gap:{max(1,r(d*0.9))}px;'
             f'padding-left:{pad}px;background:#FFFFFF0A;border-bottom:0.5px solid #FFFFFF14;flex-shrink:0">{dots}</div>')
    lh = max(1, r(h*0.045)); g = max(1.5, r(h*0.06))
    if kind == "editor":
        side_w = r(w*0.26)
        lines = "".join(f'<div style="height:{lh}px;width:{p}%;border-radius:{lh}px;background:{c}"></div>'
                        for p, c in [(70,"#C792EA80"),(52,"#FFFFFF33"),(84,"#82AAFF80"),(40,"#FFFFFF26"),(66,"#C3E88D73"),(30,"#FFFFFF26")])
        side = "".join(f'<div style="height:{lh}px;width:{p}%;border-radius:{lh}px;background:#FFFFFF{a}"></div>' for p,a in [(80,"2E"),(60,"1F"),(70,"1F"),(50,"1F")])
        body = (f'<div style="flex-grow:1;display:flex">'
                f'<div layer-name="Sidebar" style="width:{side_w}px;background:#00000026;display:flex;flex-direction:column;gap:{g}px;padding:{g}px {max(1.5,r(g*0.8))}px;flex-shrink:0">{side}</div>'
                f'<div layer-name="Code" style="flex-grow:1;display:flex;flex-direction:column;gap:{g}px;padding:{g}px">{lines}</div></div>')
        bg = "#1C2029"
    else:  # canvas / photo
        ins = max(2, r(h*0.08))
        body = (f'<div style="flex-grow:1;display:flex;padding:{ins}px;gap:{ins}px">'
                f'<div layer-name="Artwork" style="flex-grow:1;border-radius:{max(1,r(rad*0.7))}px;'
                f'background:radial-gradient(80% 90% at 30% 20%, #FFB86B 0%, #F0648A 45%, #6A4CE0 100%);box-shadow:0 0 0 0.5px #FFFFFF1F inset"></div>'
                f'<div layer-name="Inspector" style="width:{r(w*0.22)}px;display:flex;flex-direction:column;gap:{g}px;flex-shrink:0">'
                + "".join(f'<div style="height:{lh}px;width:{p}%;border-radius:{lh}px;background:#FFFFFF{a}"></div>' for p,a in [(90,"33"),(60,"1F"),(75,"1F"),(45,"1F")])
                + '</div></div>')
        bg = "#232833"
    return (f'<div layer-name="{name}" style="position:absolute;left:{r(x)}px;top:{r(y)}px;width:{r(w)}px;height:{r(h)}px;'
            f'border-radius:{rad}px;background:{bg};overflow:clip;display:flex;flex-direction:column;'
            f'box-shadow:0 0 0 0.5px #FFFFFF26, 0 {max(1,r(s*0.03))}px {max(2,r(s*0.08))}px #00000080">{title}{body}</div>')

def menubar(sw, sh):
    mb = max(3, r(sh*0.06)); bh = max(1, r(mb*0.32)); g = max(2, r(sw*0.025))
    items = "".join(f'<div style="height:{bh}px;width:{r(sw*p)}px;border-radius:{bh}px;background:#FFFFFF{a};flex-shrink:0"></div>'
                    for p,a in [(0.03,"B3"),(0.06,"80"),(0.04,"59"),(0.05,"59")])
    right = "".join(f'<div style="height:{bh}px;width:{r(sw*p)}px;border-radius:{bh}px;background:#FFFFFF80;flex-shrink:0"></div>' for p in [0.025,0.025,0.07])
    return (f'<div layer-name="Menu bar" style="position:absolute;left:0;top:0;right:0;height:{mb}px;background:#0000004D;'
            f'display:flex;align-items:center;justify-content:space-between;padding:0 {g}px">'
            f'<div style="display:flex;gap:{g}px;align-items:center">{items}</div><div style="display:flex;gap:{g}px;align-items:center">{right}</div></div>'), mb

def screen_content(sw, sh, state, simple=False):
    if state == "off":
        return OFF, ""
    if state == "connecting":
        return WALL, ""   # wallpaper only, dimmed via opacity
    if simple:
        return WALL, window(sw*0.14, sh*0.22, sw*0.62, sh*0.56, sw, "canvas", "Window")[0:0] or \
            f'<div layer-name="Window" style="position:absolute;left:{r(sw*0.16)}px;top:{r(sh*0.24)}px;width:{r(sw*0.56)}px;height:{r(sh*0.52)}px;border-radius:2px;background:#232833;box-shadow:0 0 0 0.5px #FFFFFF26"></div>'
    mb_html, mb = menubar(sw, sh)
    if state == "continues":
        win = window(-sw*0.30, sh*0.24, sw*0.62, sh*0.58, sw, "canvas", "Window (continues from Mac)")
        win2 = window(sw*0.42, sh*0.16, sw*0.50, sh*0.50, sw, "editor", "Window B")
        return WALL, mb_html + win2 + win
    a = window(sw*0.06, sh*0.15, sw*0.52, sh*0.58, sw, "editor", "Window A")
    b = window(sw*0.40, sh*0.30, sw*0.54, sh*0.60, sw, "canvas", "Window B")
    return WALL, mb_html + a + b

def tablet(w, h, state="lit", name=None, simple=False, extra_style=""):
    R = r(h*0.11); edge = 1; B = max(2.5, r(h*0.058))
    sw, sh = w-2*edge-2*B, h-2*edge-2*B
    Rs = max(1.5, R-edge-B*0.6)
    bg, content = screen_content(sw, sh, state, simple)
    opacity = ";opacity:0.5" if state == "connecting" else ""
    cam = max(1.5, r(B*0.42))
    btn_h = max(1, r(h*0.012))
    btns = (f'<div layer-name="Volume" style="position:absolute;top:-{btn_h}px;left:{r(w*0.7)}px;width:{r(w*0.12)}px;height:{btn_h+0.5}px;border-radius:{btn_h}px {btn_h}px 0 0;background:linear-gradient(180deg,#6A6D73,#3A3C40)"></div>'
            f'<div layer-name="Power" style="position:absolute;top:-{btn_h}px;left:{r(w*0.1)}px;width:{r(w*0.07)}px;height:{btn_h+0.5}px;border-radius:{btn_h}px {btn_h}px 0 0;background:linear-gradient(180deg,#6A6D73,#3A3C40)"></div>') if w >= 100 else ""
    camera = (f'<div layer-name="Front camera" style="position:absolute;top:{r((B-cam)/2)}px;left:{r((w-2*edge-cam)/2)}px;width:{cam}px;height:{cam}px;border-radius:50%;'
              f'background:radial-gradient(circle at 35% 35%, #3A4A6A 0%, #0E1320 55%, #050608 100%);box-shadow:0 0 0 0.5px #FFFFFF14"></div>')
    glass = f'<div layer-name="Glass" style="position:absolute;left:0;top:0;right:0;bottom:0;background:{GLASS}"></div>'
    name = name or f"Device art / Tablet ({state})"
    return (f'<div layer-name="{name}" style="position:relative;width:{w}px;height:{h}px;flex-shrink:0;display:flex;padding:{edge}px;border-radius:{R}px;'
            f'background:linear-gradient(180deg,#76797F 0%,#3B3D42 14%,#26272B 55%,#34363B 92%,#55585E 100%);'
            f'box-shadow:#00000066 0px {r(h*0.1)}px {r(h*0.2)}px -{r(h*0.08)}px, #00000040 0px 1px 2px{extra_style}">{btns}'
            f'<div layer-name="Bezel" style="flex-grow:1;display:flex;position:relative;padding:{B}px;border-radius:{R-edge}px;background:#050506;box-shadow:inset 0 0 0 0.5px #FFFFFF1A">'
            f'{camera}<div layer-name="Screen" style="flex-grow:1;position:relative;overflow:clip;border-radius:{Rs}px;background:{bg}">'
            f'<div layer-name="Content" style="position:absolute;left:0;top:0;right:0;bottom:0{opacity}">{content}</div>{glass}</div></div></div>')

def laptop(lw, lh, name="Device art / Laptop"):
    # lid
    edge = 1; bz = max(4, r(lh*0.045)); bzb = r(bz*1.6)
    sw, sh = lw-2*edge-2*bz, lh-2*edge-bz-bzb
    notch_w, notch_h = r(lw*0.1), r(bz*1.1)
    mb_html, mb = menubar(sw, sh)
    win = window(sw*0.58, sh*0.26, sw*0.62, sh*0.58, sw, "canvas", "Window (spans to tablet)")
    win2 = window(sw*0.07, sh*0.14, sw*0.44, sh*0.50, sw, "editor", "Window A")
    dock_w = r(sw*0.42); dock_h = max(5, r(sh*0.09)); ic = r(dock_h*0.66)
    cols = ["linear-gradient(160deg,#5AC8FA,#007AFF)","linear-gradient(160deg,#FFD60A,#FF9F0A)","linear-gradient(160deg,#30D158,#248A3D)",
            "linear-gradient(160deg,#BF5AF2,#5E5CE6)","linear-gradient(160deg,#FF6482,#FF375F)","linear-gradient(160deg,#E5E5EA,#8E8E93)","linear-gradient(160deg,#64D2FF,#0A84FF)"]
    icons = "".join(f'<div style="width:{ic}px;height:{ic}px;border-radius:{r(ic*0.24)}px;background:{c};flex-shrink:0"></div>' for c in cols)
    dock = (f'<div layer-name="Dock" style="position:absolute;bottom:{r(sh*0.025)}px;left:{r((sw-dock_w)/2)}px;width:{dock_w}px;height:{dock_h}px;border-radius:{r(dock_h*0.32)}px;'
            f'background:#FFFFFF1F;box-shadow:inset 0 0 0 0.5px #FFFFFF33;display:flex;align-items:center;justify-content:center;gap:{r(ic*0.3)}px">{icons}</div>')
    glass = f'<div layer-name="Glass" style="position:absolute;left:0;top:0;right:0;bottom:0;background:{GLASS}"></div>'
    lid = (f'<div layer-name="Lid" style="width:{lw}px;height:{lh}px;flex-shrink:0;display:flex;padding:{edge}px;border-radius:{r(lh*0.07)}px {r(lh*0.07)}px {r(lh*0.025)}px {r(lh*0.025)}px;'
           f'background:linear-gradient(180deg,#7A7D83 0%,#3E4045 10%,#2A2B2F 100%)">'
           f'<div layer-name="Bezel" style="flex-grow:1;display:flex;position:relative;padding:{bz}px {bz}px {bzb}px;border-radius:{r(lh*0.07)-1}px {r(lh*0.07)-1}px {max(1,r(lh*0.025)-1)}px {max(1,r(lh*0.025)-1)}px;background:#050506;box-shadow:inset 0 0 0 0.5px #FFFFFF1A">'
           f'<div layer-name="Screen" style="flex-grow:1;position:relative;overflow:clip;border-radius:{max(1.5,r(lh*0.03))}px;background:{WALL}">{mb_html}{win2}{win}{dock}{glass}'
           f'<div layer-name="Notch" style="position:absolute;top:0;left:{r((sw-notch_w)/2)}px;width:{notch_w}px;height:{notch_h}px;border-radius:0 0 {r(notch_h*0.5)}px {r(notch_h*0.5)}px;background:#050506;display:flex;align-items:center;justify-content:center">'
           f'<div style="width:{r(notch_h*0.4)}px;height:{r(notch_h*0.4)}px;border-radius:50%;background:radial-gradient(circle at 35% 35%,#3A4A6A,#050608)"></div></div>'
           f'</div></div></div>')
    bw = r(lw*1.16); bh = max(6, r(lh*0.055))
    base = (f'<div layer-name="Base" style="position:relative;width:{bw}px;height:{bh}px;flex-shrink:0;border-radius:1px 1px {r(bh*0.9)}px {r(bh*0.9)}px;'
            f'background:linear-gradient(180deg,#9A9DA3 0%,#5C5F65 30%,#36383C 75%,#1E1F22 100%);box-shadow:#00000080 0px {r(bh*1.2)}px {r(bh*2)}px -{r(bh*0.6)}px">'
            f'<div layer-name="Thumb notch" style="position:absolute;top:0;left:{r((bw-lw*0.16)/2)}px;width:{r(lw*0.16)}px;height:{r(bh*0.4)}px;border-radius:0 0 {r(bh*0.4)}px {r(bh*0.4)}px;background:linear-gradient(180deg,#2A2B2F,#4A4C51)"></div></div>')
    return (f'<div layer-name="{name}" style="display:flex;flex-direction:column;align-items:center;flex-shrink:0">{lid}{base}</div>')

out = {
 "hero_lit": tablet(148,100,"lit"),
 "hero_off": tablet(148,100,"off"),
 "hero_connecting": tablet(148,100,"connecting"),
 "card_lit": tablet(116,78,"lit"),
 "card_off": tablet(116,78,"off"),
 "mini_lit": tablet(58,40,"lit",simple=True),
 "stage_tablet": tablet(168,114,"continues", name="Device art / Tablet"),
 "stage_laptop": laptop(240,154),
}
json.dump(out, open(sys.argv[1],"w"), indent=0)
for k,v in out.items(): print(k, len(v))
