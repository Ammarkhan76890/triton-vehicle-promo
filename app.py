from flask import Flask, render_template, request, jsonify, send_file, Response
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from PIL import Image, ImageOps
from io import BytesIO
import requests, re, zipfile, base64, soupsieve

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 150 * 1024 * 1024
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36', 'Referer':'https://www.beforward.jp/'}
TIMEOUT=30

def get_page(url):
    p=urlparse(url)
    if p.scheme not in ('http','https') or not p.netloc: raise ValueError('Valid BeForward listing URL paste karein.')
    if 'beforward.' not in p.netloc.lower(): raise ValueError('Sirf BeForward listing link use karein.')
    r=requests.get(url,headers=HEADERS,timeout=TIMEOUT); r.raise_for_status()
    return r.text, r.url

def image_url(u, base):
    if not u: return ''
    u=urljoin(base, u.strip().replace('\\/','/'))
    p=urlparse(u)
    if p.scheme not in ('http','https'): return ''
    if not re.search(r'\.(?:jpe?g|png|webp)(?:$|\?)',u,re.I): return ''
    bad=['logo','icon','share','facebook','twitter','whatsapp','banner','flag','payment','button','sprite','avatar','arrow','loading','noimage','no-image']
    if any(x in u.lower() for x in bad): return ''
    return u

def extract_candidates(soup, base):
    found=[]
    # Prioritise image elements nested in likely gallery/car-photo containers.
    for img in soup.find_all(['img','source']):
        attrs=[img.get('src'),img.get('data-src'),img.get('data-original'),img.get('data-lazy-src'),img.get('data-zoom-image'),img.get('data-large'),img.get('srcset')]
        parent=img
        context=''
        for _ in range(4):
            if not parent: break
            context += ' '+str(parent.get('class',''))+' '+str(parent.get('id',''))
            parent=parent.parent
        priority=bool(re.search(r'gallery|slider|slide|vehicle|car.?image|main.?photo|thumb',context,re.I))
        for val in attrs:
            if not val: continue
            if ' ' in val and ',' in val: val=val.split(',')[0].strip().split(' ')[0]
            u=image_url(val,base)
            if u: found.append((u,priority))
    # Image URLs embedded in scripts (lazy gallery data).
    raw=str(soup).replace('\\/','/')
    for x in re.findall(r'https?://[^\"\'\s<>]+?\.(?:jpg|jpeg|png|webp)(?:\?[^\"\'\s<>]*)?',raw,re.I):
        u=image_url(x,base)
        if u: found.append((u,True))
    # Deduplicate while keeping priority images first.
    out=[]; seen=set()
    for u,pri in sorted(found,key=lambda x:not x[1]):
        if u not in seen: seen.add(u); out.append(u)
    return out

def download_image(url):
    r=requests.get(url,headers=HEADERS,timeout=TIMEOUT); r.raise_for_status()
    im=ImageOps.exif_transpose(Image.open(BytesIO(r.content))).convert('RGB')
    return im

def crop_reference_strip(im):
    # Trim only a narrow bottom band so the reference-number strip is removed
    # while preserving as much of the vehicle photo as possible.
    w, h = im.size
    cut = max(1, round(h * 0.07))
    return im.crop((0, 0, w, h - cut))

def jpeg_bytes(im, quality=94):
    b=BytesIO(); im.save(b,'JPEG',quality=quality,optimize=True); return b.getvalue()


FEATURE_LABELS = [
    'CD Player','Sun Roof','Leather Seat','Alloy Wheels','Power Steering','Power Window','A/C','ABS','Airbag','Radio','CD Changer','DVD','TV','Power Seat','Back Tire','Grill Guard','Rear Spoiler','Central Locking','Jack','Spare Tire','Wheel Spanner','Fog Lights','Back Camera','Push Start','Keyless Entry','ESC','360 Degree Camera','Body Kit','Side Airbag','Power Mirror','Side Skirts','Front Lip Spoiler','Navigation','Turbo','Power Slide Door','Non Smoker'
]

def is_orange(value):
    """Return True for common orange CSS colors (including RGB/HSL forms)."""
    if not value:
        return False
    v = value.strip().lower()
    if any(name in v for name in ('orange', 'darkorange', 'orangered', 'coral')):
        return True
    # Hex colors
    m = re.search(r'#([0-9a-f]{3}|[0-9a-f]{6})\b', v)
    if m:
        h = m.group(1)
        if len(h) == 3:
            rgb = tuple(int(c * 2, 16) for c in h)
        else:
            rgb = tuple(int(h[i:i+2], 16) for i in (0, 2, 4))
        r, g, b = rgb
        return r >= 180 and g >= 55 and g <= 210 and b <= 100 and r > g
    # RGB/RGBA colors
    m = re.search(r'rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)', v)
    if m:
        r, g, b = (float(x) for x in m.groups())
        return r >= 180 and 55 <= g <= 210 and b <= 100 and r > g
    # HSL/HSLA colors: orange hue is approximately 15-45 degrees.
    m = re.search(r'hsla?\(\s*([\d.]+)', v)
    if m:
        hue = float(m.group(1)) % 360
        return 15 <= hue <= 48
    return False


def _css_declarations(text):
    props = {}
    for part in (text or '').split(';'):
        if ':' not in part:
            continue
        k, v = part.split(':', 1)
        props[k.strip().lower()] = v.strip().lower()
    return props


def _load_css_rules(soup, base):
    """Read inline and linked CSS so orange classes are detected, not just inline styles."""
    css_texts = [tag.get_text(' ', strip=False) for tag in soup.find_all('style')]
    for link in soup.find_all('link', rel=lambda x: x and 'stylesheet' in str(x).lower())[:4]:
        href = link.get('href')
        if not href:
            continue
        css_url = urljoin(base, href)
        try:
            response = requests.get(css_url, headers=HEADERS, timeout=4)
            if response.ok and len(response.text) < 2_000_000:
                css_texts.append(response.text)
        except Exception:
            continue

    rules = []
    for css in css_texts:
        css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
        # Basic selector/declaration parsing; nested at-rules are intentionally ignored.
        for selectors, declarations in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
            props = _css_declarations(declarations)
            if not props:
                continue
            if not any(is_orange(props.get(k, '')) for k in ('color', 'background', 'background-color', 'border-color')):
                continue
            for selector in selectors.split(','):
                selector = selector.strip()
                if not selector or selector.startswith('@'):
                    continue
                rules.append((selector, props))
    return rules


def _orange_on_element(element, rules, soup):
    """Check an item's own styles and the text/icon descendants for orange."""
    candidates = [element] + list(element.find_all(True))
    # Text color can be inherited from a small number of wrapper elements.
    ancestors = []
    parent = element.parent
    for _ in range(3):
        if not parent or getattr(parent, 'name', None) in ('body', 'html'):
            break
        ancestors.append(parent)
        parent = parent.parent

    for node in candidates:
        styles = {}
        styles.update(_css_declarations(node.get('style', '')))
        classes = ' '.join(node.get('class', [])).lower()
        if any(word in classes for word in ('orange', 'highlight-orange', 'feature-highlight')):
            return True
        for selector, props in rules:
            try:
                if soupsieve.match(selector, node):
                    styles.update(props)
            except Exception:
                continue
        for prop in ('color', 'background', 'background-color', 'border-color'):
            if is_orange(styles.get(prop, '')):
                return True

    # Color inherited from a wrapper applies to the feature text.
    for node in ancestors:
        styles = _css_declarations(node.get('style', ''))
        classes = ' '.join(node.get('class', [])).lower()
        if any(word in classes for word in ('orange', 'highlight-orange', 'feature-highlight')):
            return True
        for selector, props in rules:
            try:
                if soupsieve.match(selector, node):
                    styles.update(props)
            except Exception:
                continue
        if is_orange(styles.get('color', '')):
            return True
    return False


def extract_features(soup, base_url=''):
    # Locate the FEATURES heading, then inspect only its nearby feature list.
    heading = None
    for node in soup.find_all(string=re.compile(r'^\s*FEATURES\s*$', re.I)):
        heading = node
        break
    if not heading:
        return ''

    rules = _load_css_rules(soup, base_url)
    found = []

    # Most BeForward layouts place feature labels in list items shortly after
    # the FEATURES heading. Limit the search to nearby lists to avoid matching
    # orange labels elsewhere on the vehicle page.
    for ul in heading.parent.find_all_next('ul', limit=5):
        for li in ul.find_all('li', recursive=True):
            label = re.sub(r'\s+', ' ', li.get_text(' ', strip=True)).strip()
            match = next((x for x in FEATURE_LABELS if x.casefold() == label.casefold()), None)
            if match and match not in found and _orange_on_element(li, rules, soup):
                found.append(match)
        if found:
            return ' | '.join(found)

    # Fallback for layouts built with div/span elements instead of <ul>.
    # Stop at the next major heading so unrelated page sections are excluded.
    parent = heading.parent
    for node in parent.find_all_next(['li', 'a', 'span', 'div', 'p', 'h2', 'h3', 'h4'], limit=100):
        if node.name in ('h2', 'h3', 'h4') and node.get_text(' ', strip=True).upper() != 'FEATURES':
            break
        label = re.sub(r'\s+', ' ', node.get_text(' ', strip=True)).strip()
        match = next((x for x in FEATURE_LABELS if x.casefold() == label.casefold()), None)
        if match and match not in found and _orange_on_element(node, rules, soup):
            found.append(match)
    return ' | '.join(found)

def scrape(url):
    raw, final=get_page(url); soup=BeautifulSoup(raw,'html.parser')
    def meta(*names):
        for n in names:
            x=soup.find('meta',attrs={'property':n}) or soup.find('meta',attrs={'name':n})
            if x and x.get('content'): return x['content'].strip()
        return ''
    title=meta('og:title','twitter:title') or (soup.title.get_text(' ',strip=True) if soup.title else '')
    title=re.sub(r'^\s*(?:BE\s*FORWARD\s*:\s*)','',title,flags=re.I).strip()
    title=re.sub(r'\s*[|\-]\s*BE FORWARD.*$','',title,flags=re.I).strip()
    txt=soup.get_text(' ',strip=True)
    def pick(pattern):
        m=re.search(pattern,txt,re.I); return m.group(1).strip() if m else ''
    urls=extract_candidates(soup,final)
    og=meta('og:image','twitter:image')
    og=image_url(og,final)
    # og:image is a fallback for the post maker only; never mix it into gallery list.
    return {'title':title,'images':urls,'main_image':urls[0] if urls else og,
      'mileage':pick(r'(?:Mileage|Odometer)\s*[:|]?\s*([\d,]+\s*km)'),
      'engine':pick(r'(?:Engine size|Engine Size|Displacement)\s*[:|]?\s*([\d,]+\s*(?:cc|L))'),
      'fuel':pick(r'Fuel\s*[:|]?\s*(Petrol|Diesel|Hybrid|Electric)'),
      'drive':pick(r'(?:Drive|Drivetrain)\s*[:|]?\s*(2wheel drive|4wheel drive|2WD|4WD)'),
      'steering':pick(r'Steering\s*[:|]?\s*(Right|Left)'), 'seats':pick(r'Seats\s*[:|]?\s*(\d+)'),
      'doors':pick(r'Doors\s*[:|]?\s*(\d+)'), 'trans':pick(r'(?:Transmission|Trans\.)?\s*[:|]?\s*(Automatic|Manual|CVT)\b'),
      'reg':pick(r'(?:Registration\s*Year/month|Registration Year/month)\s*[:|]?\s*(20\d{2}/\d{1,2})'),
      'features':extract_features(soup, final)}

@app.get('/')
def index(): return render_template('index.html')

@app.post('/api/fetch')
def fetch():
    try: return jsonify(scrape((request.json or {}).get('url','').strip()))
    except Exception as e: return jsonify({'error':str(e)}),400

@app.get('/api/image')
def image_proxy():
    try:
        u=request.args.get('url',''); im=download_image(u)
        im=crop_reference_strip(im)
        return Response(jpeg_bytes(im,94),mimetype='image/jpeg',headers={'Cache-Control':'no-store'})
    except Exception as e: return Response(str(e),status=400)

@app.post('/api/reference-preview')
def reference_preview():
    try:
        d=scrape((request.json or {}).get('url','').strip())
        photos=[]; seen=set(); total=len(d['images'])
        for u in d['images'][:100]:
            if u in seen: continue
            seen.add(u)
            try:
                im=download_image(u)
                # Discard small controls, icons, badges and non-car UI graphics.
                if im.width < 500 or im.height < 300: continue
                clean=crop_reference_strip(im)
                thumb=clean.copy(); thumb.thumbnail((520,390))
                data='data:image/jpeg;base64,'+base64.b64encode(jpeg_bytes(thumb,82)).decode('ascii')
                photos.append({'name':f'vehicle_{len(photos)+1:02d}.jpg','preview':data,'source':u,'width':im.width,'height':im.height})
            except Exception: continue
        if not photos:
            raise ValueError('Is listing se actual gallery photos fetch nahi ho sakin. BeForward ne images block ki hain ya page ne gallery URLs expose nahi kiye.')
        return jsonify({'photos':photos,'count':len(photos),'total_found':total})
    except Exception as e: return jsonify({'error':str(e)}),400

@app.post('/api/reference-download')
def reference_download():
    try:
        urls=(request.json or {}).get('urls',[])
        if not urls: raise ValueError('Pehle vehicle photos load karein.')
        mem=BytesIO(); count=0
        with zipfile.ZipFile(mem,'w',zipfile.ZIP_DEFLATED) as z:
            for u in urls[:100]:
                try:
                    im=download_image(u)
                    if im.width < 500 or im.height < 300: continue
                    clean=crop_reference_strip(im)
                    z.writestr(f'vehicle_{count+1:02d}_clean.jpg',jpeg_bytes(clean,95)); count+=1
                except Exception: continue
        if not count: raise ValueError('Koi valid vehicle photo process nahi hui.')
        mem.seek(0)
        return send_file(mem,mimetype='application/zip',as_attachment=True,download_name='vehicle_photos_reference_removed.zip')
    except Exception as e: return jsonify({'error':str(e)}),400

if __name__=='__main__': app.run(host='127.0.0.1',port=5000,debug=False)
