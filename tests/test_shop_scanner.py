import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from shop_scanner.scan import *

CONFIG=json.loads(Path("shop_scanner/shops.json").read_text())
SHOPS={s["id"]:s for s in CONFIG}
EMPTY=(set(),{},set())

def schema_html(status="InStock",more="",price="15.95"):
    p={"@type":"Product","name":"Example Artist – Example EP","mpn":"TEST001","brand":{"name":"Example Label"},"description":"12inch Vinyl","offers":{"@type":"Offer","price":price,"priceCurrency":"EUR","availability":"https://schema.org/"+status}}
    return '<script type="application/ld+json">'+json.dumps({"@graph":[p]})+'</script><main>Ready to ship '+more+'</main>'

def hw_html(fmt='EP',add=True):
    return f'''<div><a href="/label/example/">Example Label</a>
    <a title="Example Artist: Example EP" href="/12345/example-artist/example-ep/">TEST001</a>
    <h2><a title="Example Artist" href="/act/example-artist/">Example Artist:</a> <span>Example EP</span></h2>
    {'<a href="#add/12345" title="add “Example Artist: Example EP” to your order">'+fmt+' € 17.5</a>' if add else 'Out of stock'}
    <a href="https://media.hardwax.com/audio/12345_A1.mp3" title="Example Artist: Example Track">A1</a></div>'''

def oye_html(status="In Stock, Shipping 1-2 Days"):
    return f'''<div class="product__info"><h2 class="product__info__artist">Example Artist</h2>
    <h2 class="product__info__name">Example EP</h2><h5 class="product__info__label">Example Label</h5>
    <div class="product__info__price">16.95 €</div><div class="add-to-cart-button available">Add To Cart</div>
    <div class="product__info__footer">{status}<span class="pressing">12“ | 2026 - EU | New</span></div></div>
    <div>Cat No TEST001</div><h4>Tracklist</h4>Track 1 Track 2<h3>More from Example Artist</h3>Out of stock'''

class ScannerTests(unittest.TestCase):
    def test_schema_in_stock(self):
        r=parse_schema(SHOPS["deejay"],"https://www.deejay.de/example",DOM(schema_html()).root)
        self.assertTrue(qualify(r,EMPTY,EMPTY)["eligible"])
    def test_preorder_is_not_eligible_even_with_ready_text(self):
        for st in ("PreOrder","BackOrder","OutOfStock","Unknown"):
            r=parse_schema(SHOPS["deejay"],"https://www.deejay.de/example",DOM(schema_html(st)).root)
            self.assertFalse(qualify(r,EMPTY,EMPTY)["eligible"])
    def test_bad_price(self):
        r=parse_schema(SHOPS["deejay"],"https://www.deejay.de/example",DOM(schema_html(price="nan")).root)
        self.assertFalse(qualify(r,EMPTY,EMPTY)["eligible"])
    def test_hardwax_physical(self):
        r=parse_hardwax(SHOPS["hardwax"],"https://hardwax.com/12345/example-artist/example-ep/",DOM(hw_html()).root)
        self.assertTrue(qualify(r,EMPTY,EMPTY)["eligible"])
        self.assertEqual(r["tracks"][0]["name"],"Example Track")
        self.assertEqual(r["price"],"17.50")
    def test_hardwax_digital(self):
        r=parse_hardwax(SHOPS["hardwax"],"https://hardwax.com/12345/example-artist/example-ep/",DOM(hw_html("7 MP3s")).root)
        self.assertFalse(qualify(r,EMPTY,EMPTY)["eligible"])
    def test_hardwax_out(self):
        r=parse_hardwax(SHOPS["hardwax"],"https://hardwax.com/12345/example-artist/example-ep/",DOM(hw_html(add=False)).root)
        self.assertEqual(r["availability"],"out_of_stock")
    def test_oye(self):
        r=parse_oye(SHOPS["oye"],"https://oye-records.com/releases/example-ep",DOM(oye_html()).root)
        self.assertTrue(qualify(r,EMPTY,EMPTY)["eligible"])
        self.assertEqual(r["label"],"Example Label")
    def test_oye_backorder(self):
        r=parse_oye(SHOPS["oye"],"https://oye-records.com/releases/example-ep",DOM(oye_html("Backorder")).root)
        self.assertFalse(qualify(r,EMPTY,EMPTY)["eligible"])
    def test_robots(self):
        rules,delay=robots_rules("User-agent: *\nDisallow: /cart/\nDisallow: /private/*\nAllow: /private/public$\nCrawl-delay: 15")
        self.assertEqual(delay,15)
        self.assertFalse(allowed(rules,"https://a.com/cart/abc"))
        self.assertTrue(allowed(rules,"https://a.com/private/public"))
        self.assertFalse(allowed(rules,"https://a.com/private/publicmore"))
    def test_content_signal(self):
        with self.assertRaises(ScanError):
            robots_rules("User-agent: *\nContent-Signal: search=yes,use=reference\nAllow: /")
    def test_collect_links_isolates_origin(self):
        h='<a href="/12345/a/b/?track=1">a</a><a href="https://evil.example/12345/a/b/">b</a><a href="/basket/">c</a>'
        self.assertEqual(links(DOM(h).root,SHOPS["hardwax"],"https://hardwax.com"),["https://hardwax.com/12345/a/b/"])
    def test_discogs_collision(self):
        r=parse_schema(SHOPS["deejay"],"https://www.deejay.de/example",DOM(schema_html()).root)
        col=({("exampleartist","exampleep")},{},set())
        self.assertFalse(qualify(r,col,EMPTY)["eligible"])
        collision=(set(),{"test001":{("otherlabel","otherartist","othertitle")}},set())
        self.assertFalse(qualify(r,collision,EMPTY)["eligible"])
        self.assertEqual(qualify(r,EMPTY,col)["wantlist_match"],"exact_artist_title")
    def test_changes(self):
        x={"shop":"a","url":"https://a.com/b","price":"10.00","currency":"EUR","availability":"out_of_stock"}
        y=dict(x,price="12.00",availability="in_stock")
        self.assertEqual([e["event"] for e in changes([x],[y])],["restock","price_changed"])
        self.assertEqual(changes([x],[]),[])
        self.assertEqual(changes([], [y])[0]["event"],"first_seen")
    def test_discogs_counts_and_freshness(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            (p/"collection.json").write_text('{"releases":[]}')
            (p/"wantlist.json").write_text('{"wants":[]}')
            (p/"status.json").write_text(json.dumps({"collection_items":0,"wantlist_items":0,"last_successful_sync":now()}))
            self.assertEqual(index_discogs(p)[0],EMPTY)
            (p/"status.json").write_text(json.dumps({"collection_items":1,"wantlist_items":0,"last_successful_sync":now()}))
            with self.assertRaises(ScanError): index_discogs(p)
    def test_failed_discogs_clears_eligible(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); out=p/"out"
            self.assertEqual(run(p,out,CONFIG,1),2)
            self.assertEqual(json.loads((out/"inventory.json").read_text())["items"],[])
    def test_end_to_end_mock(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); out=p/"out"
            (p/"collection.json").write_text('{"releases":[]}')
            (p/"wantlist.json").write_text('{"wants":[]}')
            (p/"status.json").write_text(json.dumps({"collection_items":0,"wantlist_items":0,"last_successful_sync":now()}))
            shop=dict(SHOPS["hardwax"],lists=["/this-week/"])
            class FakeClient:
                def __init__(self,shop): pass
                def fetch(self,url):
                    return '<a href="/12345/example-artist/example-ep/">A</a>' if url.endswith("/this-week/") else hw_html()
            with patch("shop_scanner.scan.Client",FakeClient):
                self.assertEqual(run(p,out,[shop],1),0)
            inv=json.loads((out/"inventory.json").read_text())
            self.assertEqual(len(inv["items"]),1)
            self.assertTrue(inv["items"][0]["eligible"])

if __name__=="__main__": unittest.main()

class CloneTests(unittest.TestCase):
    def test_in_stock_and_out_of_stock(self):
        for st in ("in stock","out of stock"):
            html=f'''<h1 itemprop="author">Example Artist</h1><h2>Example EP</h2>
            <table><tr><td itemprop="material">12inch</td><td><span itemprop="recordLabel">Example Label</span>
            <span itemprop="catalogNumber">TEST001</span></td><td class="status">{st}</td>
            <td><button class="addtocart" data-url="/cart/add/123">€ 13,99</button></td></tr></table>'''
            r=parse_clone(SHOPS["clone"],"https://clone.nl/item123.html",DOM(html).root)
            self.assertEqual(qualify(r,EMPTY,EMPTY)["eligible"],st=="in stock")
    def test_repress_matching(self):
        self.assertEqual(title_norm("Example EP (Repress)"),title_norm("Example EP"))
