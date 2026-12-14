// Called from the socket-only browser test after it creates the synthetic partner.
const assert = require("node:assert/strict");

module.exports = async function orders(page,go,done) {
  const box = page.locator("#dialog");
  const field = (name,root=box)=>root.locator('[name="'+name+'"]');
  const begin = async (module,view)=>{
    await go(module,view);
    await page.locator("#content #new").click();
    await box.waitFor({state:"visible"});
  };
  const submit = async path=>{
    const [response] = await Promise.all([
      page.waitForResponse(r=>r.request().method()==="POST" && new URL(r.url()).pathname.endsWith("/"+path)),
      box.locator('button[type="submit"]').click(),
    ]);
    assert.equal(response.status(),201,path+" failed");
    const result = await response.json();
    assert(result.id>0);
    await box.waitFor({state:"hidden"});
    await done();
    return result;
  };
  const choose = async (input,text)=>{
    const option = input.locator("option").filter({hasText:text});
    await option.waitFor({state:"attached"});
    const value = await option.getAttribute("value");
    assert(value !== null && value !== "");
    await input.selectOption({value});
  };
  const sku="МО-22", depot="Склад текстилю";
  await begin("catalog","products");
  await field("name").fill("Тканина для оббивки");
  await field("sku").fill(sku);
  await field("base_uom_code").selectOption({label:"м"});
  const product = await submit("products");
  assert.equal(product.sku,sku);
  assert.equal(product.base_uom_code,"m");
  await page.locator("#content").getByText(sku,{exact:true}).first().waitFor();

  await begin("stock","warehouses");
  await field("name").fill(depot);
  const warehouse = await submit("warehouses");
  assert.equal(warehouse.name,depot);
  assert.equal(warehouse.company_id,product.company_id);
  await page.locator("#content").getByText(depot,{exact:true}).first().waitFor();

  const sale="ЗМ-2201", purchase="РХ-2202";
  for (const [section,view,number,direction,kind] of [
    ["sales","orders",sale,"sale","order"],
    ["purchases","invoices",purchase,"purchase","invoice"],
  ]) {
    await begin(section,view);
    await field("number").fill(number);
    await field("document_date").fill("2026-11-24");
    await choose(field("counterparty_id"),"Клен Тест");
    const lines = box.locator("fieldset.line");
    const count = direction==="sale"?2:1;
    if (count===2) await box.locator("button.addline").click();
    assert.equal(await lines.count(),count);
    for (let i=0;i<count;i++) {
      const row = lines.nth(i);
      await choose(field("product_id",row),sku);
      await choose(field("warehouse_id",row),depot);
      await field("quantity",row).fill(i?"1,025":"2.125");
      await field("unit_price",row).fill(i?"100.0001":"131.5001");
      await field("tax_rate_code",row).selectOption({label:"20 %"});
      await field("tax_recognition_method",row).selectOption({label:"Перша подія"});
      await field("tax_price_mode",row).selectOption({label:"Ціна з ПДВ"});
    }
    if (count===2) {
      // The second row needs a price mode. Inline validation must keep the first row intact.
      const mode = field("tax_price_mode",lines.nth(1));
      await mode.selectOption({value:""});
      await box.locator('button[type="submit"]').click();
      await box.getByRole("alert").filter({hasText:"Позиція 2"}).waitFor();
      assert.equal(await field("unit_price",lines.first()).inputValue(),"131.5001");
      await mode.selectOption({label:"Ціна з ПДВ"});
    }
    const result = await submit("trade-documents");
    assert.equal(result.company_id,product.company_id);
    assert.equal(result.direction,direction);
    assert.equal(result.kind,kind);
    assert.equal(result.number,number);
    assert.equal(result.status,"draft");
    assert.equal(result.currency_code,"UAH");
    assert.equal(result.lines.length,count);
    for (const row of result.lines) {
      assert.equal(row.product_id,product.id);
      assert.equal(row.warehouse_id,warehouse.id);
      assert.equal(row.tax_rate_code,"VAT20");
      assert.equal(row.tax_recognition_method,"first_event");
      assert.equal(row.tax_price_mode,"inclusive");
      assert.equal(Number(row.quantity),row.line_number===1?2.125:1.025);
      assert.equal(String(row.unit_price),row.line_number===1?"131.5001":"100.0001");
    }
    await page.locator("#content").getByText(number,{exact:true}).first().waitFor();
    await go(section,"positions");
    const content = page.locator("#content");
    assert.equal(await content.getByText(number,{exact:true}).count(),count);
    assert.equal(await content.getByText(direction==="sale"?purchase:sale,{exact:true}).count(),0);
    assert((await content.textContent()).includes(sku));
  }
};
