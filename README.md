# bill2bean

把支付宝、微信支付和工商银行信用卡账单转换成可人工核对的 CSV，再导出 Beancount。

支持的输入文件：

- 支付宝导出的 CSV，或支付宝 App 邮件里的加密 ZIP。
- 微信支付导出的 xlsx，或微信邮件里的加密 ZIP。
- 工商银行信用卡对账单邮件 eml。

示例命令里的 `*` 表示平台导出文件名中的日期、时间戳等可变部分。

## Quick Start

生成核对表：

```bash
python3 -m bill2bean.cli review -c config.toml -o review.csv \
  '支付宝交易明细*.csv' \
  '微信支付账单流水文件*.xlsx' \
  '中国工商银行客户对账单*.eml'
```

支付宝和微信邮件里的加密 ZIP 可以直接传入；ZIP 内应分别包含一个 CSV 或 xlsx 账单文件。如果不使用 `--zip-password`，程序会在遇到加密 ZIP 时询问密码：

```bash
python3 -m bill2bean.cli review -c config.toml -o review.csv \
  '支付宝交易明细*.zip' \
  '微信支付账单流水文件*.zip'
```

已有人工编辑过的核对表时，可以复用旧审核结果：

```bash
python3 -m bill2bean.cli review -c config.toml -o review.csv \
  --previous-review review.csv \
  '支付宝交易明细*.csv' \
  '微信支付账单流水文件*.xlsx'
```

`--previous-review` 按 `uid` 匹配旧行。旧 CSV 中已编辑的 action、账户、AA/share、备注、tags/links 等字段会覆盖本次自动生成结果；新交易仍按当前配置生成。这个流程适合在信用卡出账日前先用微信/支付宝账单增量核对，出账后加入信用卡账单定稿。

编辑 `review.csv` 后导出：

```bash
python3 -m bill2bean.cli export review.csv -o imported.bean
```

如果希望导出的文件能被 Fava 直接打开核对：

```bash
python3 -m bill2bean.cli export review.csv -o imported.bean \
  --accounts accounts.bean \
  --with-header \
  --operating-currency CNY
```

这会写入 `include "accounts.bean"`、`option "operating_currency" "CNY"` 和 `option "render_commas" "True"`。

导出时可以筛选来源和日期：

```bash
python3 -m bill2bean.cli export review.csv -o imported.bean \
  --accounts accounts.bean \
  --include-source wechat,alipay \
  --exclude-source icbc_credit \
  --start-date YYYY-MM-DD --end-date YYYY-MM-DD
```

`--include-source` 和 `--exclude-source` 可以重复使用，也可以用逗号分隔。日期起止都包含。如果传入 `--accounts`，只校验实际导出分录用到的账户。

## Review CSV

`review.csv` 是主要人工界面。列顺序按核对流程排列：`uid` 在行首，`action` 和 `review_level` 后面是常需人工填写的 `aa_amount`、`share`、`share_amount`、`discount_amount`、`coupon_label` 和投资覆盖字段；长的 `source_id` 放在最后。日期不单独输出，导出 Beancount 时从 `time` 取日期。

常用 `action`：

- `post`：正常导出。
- `skip`：不导出，常用于重复项、平台内同账户转账和安全跳过的中性交易。
- `transfer`：账户间转账。支付平台发起的信用卡还款会先作为候选转账，匹配到信用卡账单还款入账后补全目标信用卡账户。
- `reimburse`：报销条目。金额进入 CSV 行的 `receivable_account`，其默认值来自配置项 `reimburse_account`。
- `invest`：支付宝基金/黄金买入卖出。普通导出跳过，只有使用基金导出参数时才输出。
- `merge_cashback`：工行刷卡金自动行，不单独导出，会合并到对应信用卡消费。

`review_level`：

- `ok`：通常无需处理。
- `check`：建议看一眼。
- `manual`：需要人工补全或确认。导出前若仍是 `manual + skip`，会强制改为 `post` 并使用默认账户或 `suspense_account` 兜底。

`tags` 会导出为 Beancount tag，`links` 会导出为 Beancount link；多个值可用空格、逗号或分号分隔。

成功去重的信用卡消费、退款、亲属卡及还款记录默认标记为 `skip,ok`。可通过配置改为 `skip,check`，方便核对匹配结果：

```toml
[review]
duplicate_review_level = "ok" # 仅允许 "ok" 或 "check"
```

匹配存在歧义时仍至少标为 `check`，不会自动跳过。读入先前的 review CSV 时仍遵循原有合并规则，旧行的审核状态可能覆盖新配置生成的状态；切换此选项不会强制重置已保存的审核结果。

输出行按审核优先级排序：`post,manual` 在最前；`skip,check` 的 duplicate 子行紧跟父行；普通审核区随后；`skip,ok` 放在最后。

## Accounts And Rules

配置文件用几类规则决定账户：

- `account_rules`：把支付账户文本映射到 Assets/Liabilities。
- `aa_account_rules`：把需要拆分的 AA/储值资产文本映射到默认 `aa_account`。
- `expense_rules`：把消费文本映射到 Expenses。
- `income_rules`：把收入文本映射到 Income。
- `merchant_alias_rules`：辅助信用卡账单与微信/支付宝账单跨来源去重。

支付宝余额/余额宝、微信零钱/零钱通由 defaults 明确指定。代码会识别平台内部转账；如果你不想在账本里区分余额和理财账户，可以把对应配置指向同一个 Beancount 账户，同账户内部转账会自动 `skip,ok`。

未知出账账户或转账对方会使用 `suspense_account`，默认 `Assets:Unknown`。这些兜底 posting 会导出为 Beancount 的 `!` posting flag，方便在 Fava 中筛查。普通默认支出账户或普通优惠收入账户不会自动加 `!`；只有 `review_reason` 中带 `flagged_account:<account>` 的账户会被标记。

## Sharing And Reimbursement

共同支出用 `share` 字段处理，偶发对外 AA 或同笔支付中的资产拆分用 `aa_amount`。`aa_amount` 可以为正或负；导出时会把这个带符号金额写入 `aa_account`，并从主支出或报销金额中扣除，再基于剩余实付净额计算 `share`。

- `share=split`：剩余实付净额一半进入 `share_account`。
- `share=whole`：剩余实付净额全部进入 `share_account`，适合亲属卡个人支出。
- `share=custom`：使用 `share_amount`。

`share_account` 的默认值来自 `default_share_account`。review 生成时，所有支出行都会带出 `receivable_account`、`aa_account` 和 `share_account`，方便人工把普通支出改成报销、AA 或共同支出；非支出行不会填这些无关账户。微信亲属卡和支付宝亲情卡交易会自动标记 `share=whole`。

`aa_amount` 也可以用于一笔支付中混有储值资产变化的场景。例如当餐消费和储值充值在同一笔支付中结算时，把实际储值净增加额填入正的 `aa_amount`；如果本次消费由已有储值余额覆盖了一部分，则填入负的 `aa_amount`。`aa_account` 设为对应储值资产账户。可用 `aa_account_rules` 为固定商户预填这个账户；金额仍需在 review 中人工填写。

团购代金券购买可用 `coupon_label` 标记。`coupon_label` 非空时，导出会把主支出 posting 写到 `coupon_account`，或使用用户已经填入的 Assets/Liabilities 类 `expense_account`，并追加 `{1.00 <currency>, "label"}` cost；金额按成本记录，不追踪券面值。支付时优惠 `discount_amount` 会计入代金券成本，其他拆分功能不与 `coupon_label` 共存：不能同时填写 `aa_amount`、`share`、`share_amount`、`original_amount/original_currency`、`commission_amount` 或投资覆盖字段。

`action=reimburse` 用于公务报销等场景。默认整笔实付净额进入 `receivable_account`；如果同时填写 `aa_amount`，则 `aa_amount` 进入 `aa_account`，剩余净额进入 `receivable_account`。报销条目支持 `discount_amount`，也支持通过 `original_amount/original_currency` 记录外币原始金额；但外币 priced posting 不会自动和 `aa_amount` 拆分，二者同时出现会报错。`reimburse` 与 `share` 不应共存；如果同时填写，会标记 `manual` 并添加 `reimburse_overrides_share`，导出仍按报销处理。

如果一笔支出在账务实质上完全不是你的消费，可以直接在 review 中把 `expense_account` 改成对应的 `Assets:Receivables:*` 账户，不必使用 `share`。

## Automatic Handling

跨账单去重默认使用日期、金额、币种、出账账户和商户文本匹配。`expense_rules` 只决定消费分类，不参与去重。

信用卡返现分为两类。实时返现会合并到对应主消费，例如工行人民币“刷卡金”；非实时返现和原消费往往不相邻，例如境外刷卡活动返现，会作为单独收入导出。默认情况下，两类返现都会进入 `cashback_income_account`。工行刷卡金可以用 `icbc_shuakajin_income_account` 单独指定收入账户。

非实时返现可用配置规则识别：

```toml
[[credit_card_cashback_rules]]
merchant_pattern = "Visa|Rewards|Rebate"
card_pattern = "1234"
income_account = "Income:Rebate:Visa"
```

规则匹配商户名，可选限制卡号，也可以用 `income_account` 指定这一类返现的收入账户；未指定时使用 `cashback_income_account`。配置规则识别出的返现会作为独立收入导出，不需要修改代码。新增会合并到主消费的实时返现模式目前需要修改 parser/匹配代码；已支持的工行实时刷卡金使用 `merge_cashback` 合并到对应消费。

支付优惠通过 `discount_amount` 和 `discount_account` 处理。`review.csv` 中的 `amount` 是账单给出的实付金额；如果存在支付优惠，`discount_amount` 表示在实付金额之外额外冲减的消费金额。微信备注中的 `已优惠...` 会自动填入 `discount_amount`。支付宝 `收/付款方式` 含 `&` 时只能判断有优惠但没有金额，会标记为 `manual`，需要人工补金额。默认优惠收入账户是 `discount_income_account`；导出时如果 `discount_amount` 非空但 `discount_account` 为空，会使用这个默认值。

`discount_amount` 在消费、报销、转账和投资中均要求非负，零或留空均允许；投资的 `cb:`／`cashback:` 金额也遵循此规则。消费时填写享受的优惠，退款（负消费）时填写本次撤回的优惠，均使用正数。退款会同时冲回对应的优惠收入；部分退款只填写本次实际撤回的优惠，未撤回则留空。独立的优惠追回应另行记账。

手续费通过 `commission_amount` 和 `commission_account` 处理。普通交易的默认手续费账户来自 `defaults.commission_account`，投资交易的默认手续费账户来自 `funds.commission_account`。

工行信用卡外币账单以“记账金额/币种”为 `amount` 和 `currency`，日期使用记账日。如果“交易金额/币种”和“记账金额/币种”不同，会额外填入 `original_amount` 和 `original_currency`；导出时消费分录使用 Beancount `@@`。退款会输出负的原始币种 posting，但 `@@` 后的总价保持正数。

还款、提现、平台账户互转等可以用 `action=transfer` 导出。`direction=transfer` 时，付款账户填入 `source_account`，收款或目标账户填入 `expense_account`；`amount` 表示付款账户的出账金额，目标账户金额按 `amount + discount_amount - commission_amount` 计算。如果原始条目是收入方向，可以使用 `action=transfer`、`direction=income`，此时按 `income_account -> source_account` 导出，方便只把原来的 `income_account` 改成实际付款账户；`amount` 表示入账金额，出账金额按 `amount - discount_amount + commission_amount` 计算。

外币信用卡购汇还款通常需要在 review 中手动改成 `action=transfer`、`direction=transfer`。此时 `amount/currency` 表示还入信用卡的外币金额，`original_amount/original_currency` 表示购汇使用的人民币金额；如果只填 `original_amount`，`original_currency` 默认按 `CNY` 处理。导出时会生成 `amount currency @@ original_amount original_currency`。带 `original_amount/original_currency` 的 transfer 不支持 `discount_amount` 或 `commission_amount`；income 行如果填写了 `original_amount/original_currency` 会报错，提示改成 transfer。

如果工行人民币区的 CNY 还款显示到了外币主卡尾号，可以用 `[icbc]` 把这些外币卡尾号重映射到默认人民币卡尾号。该规则只影响人民币区的还款类存入交易，不影响外币区、消费、退款或非还款交易：

```toml
[icbc]
foreign_card_suffixes = ["5678"]
default_rmb_card_suffix = "1234"
```

## Investment Export

直接在理财通中、未通过微信支付发起的申购和定投，其申购记录仍会显示在微信账单中；但如果撤单，账单不会将原记录标为退款，也不会包含对应的退款入账。因此程序无法从账单识别这类撤单，需要自行核对理财通交易记录，并在 `review.csv` 中将已撤单的申购改为 `action=skip`。

支付宝基金/黄金交易和微信理财通购买、赎回在 review 中标记为 `action=invest`，默认不会随普通消费导出。微信基金名称末尾的六位代码会被移除，购买及对应退款均已全额退款时跳过。两种来源共用 commodity、投资账户和结算规则配置。需要导出投资交易时同时指定 commodity 文件、基金交易输出文件和价格文件：

```bash
python3 -m bill2bean.cli export review.csv -o imported.bean \
  --accounts accounts.bean \
  --with-header \
  --fund-commodities commodities.bean \
  --fund-output \
  --price-output
```

`--fund-output` 和 `--price-output` 可以显式给出文件名；如果选项后不跟参数，则使用 `-o` 的主输出文件。程序会先合并内容再写入，每个目标文件只写一次。

默认只读取 `--price-output` 中已有的 `price` 指令；加 `--fetch-fund-prices` 才会调用 `bean-price -i -c` 抓取所需日期价格。已有文件中已覆盖本次交易所需基金价格的日期会跳过，不会重复联网抓取。启用基金导出且使用 `--with-header` 时，文件头还会 include `--fund-commodities`，并写入：

```beancount
option "booking_method" "FIFO"
option "infer_tolerance_from_cost" "TRUE"
```

Commodity 文件用 `name` 元数据和支付宝基金名称精确匹配，`asset-class` 决定资产账户映射，`price` 元数据供 `bean-price` 使用；`settlement-days` 可以覆盖卖出确认价格日的 T+N 规则。买入费率固定的基金可以设置 `buy-commission-percent`，数值按百分比填写，导出时自动按 `申购总额 * c / (100 + c)` 计算手续费并四舍五入到分：

```beancount
2020-01-01 commodity SAMPLE_FUND_000001
  name: "示例基金C"
  asset-class: "fund"
  price: "CNY:eastmoneyfund/000001"
  settlement-days: "2"
  buy-commission-percent: "0.15"
```

投资账户由共用前缀、账单 `source` 对应的平台中部和 commodity 的 `asset-class` 对应的分类后缀拼接。同一基金在不同平台共用 commodity 和价格；默认分别记录平台持仓和收益，也可以关闭平台区分。如果 commodity 没有 `settlement-days`，卖出确认价格日的 T+N 规则按 pattern 顺序匹配：

```toml
[funds]
account_prefix = "Assets:Invest"
income_account_prefix = "Income:Invest"
separate_platforms = true
default_account_suffix = "Fund"
default_income_account_suffix = "Fund"
commission_account = "Expenses:Invest:Commissions"
default_settlement_days = 1
share_precision = 2

[funds.platform_segments]
alipay = "Alipay"
wechat = "WeChat"

[funds.account_suffixes]
fund = "Fund"
au9999 = "AU9999"

[funds.income_account_suffixes]
fund = "Fund"
au9999 = "Fund"

[[funds.name_aliases]]
source = "wechat"
name = "示例基金微信名称"
commodity = "SAMPLE_FUND_000001"

[[funds.settlement_rules]]
pattern = "QDII|纳斯达克"
settlement_days = 2
```

例如微信的 `asset-class: "au9999"` 持仓进入 `Assets:Invest:WeChat:AU9999`，卖出收益进入 `Income:Invest:WeChat:Fund`。设置 `separate_platforms = false` 后省略平台中部，分别进入 `Assets:Invest:AU9999` 和 `Income:Invest:Fund`，无需平台映射。前缀、平台中部及默认后缀的默认值如上例；后缀映射由用户配置。

commodity 未填写 `asset-class` 时，使用 `default_account_suffix` 和 `default_income_account_suffix`；明确填写但缺少对应后缀映射时会报错。启用平台区分时，缺少本次交易 source 的平台映射也会报错。收益账户仅卖出时检查。旧的完整账户映射和逐平台前缀配置需要迁移为上述配置；修改平台区分设置后，应确保已有持仓位于相应账户。

基金默认按 commodity 的 `name` 匹配。平台账单使用不同名称时，可在 `funds.name_aliases` 中设置精确别名，`commodity` 指向已有 symbol；`source` 可省略，表示所有来源。未知 symbol、冲突别名或名称匹配歧义会报错。名称处理和账户选择都在导出阶段进行，已有 `review.csv` 无需增加字段或重新生成；重新导出时使用当前配置的账户。

`investment_units`、`investment_price`、`investment_price_date` 可以在 CSV 中人工覆盖自动计算。`commission_amount` 非空时会额外写入手续费账户；如果同时在 commodity 中配置了 `buy-commission-percent`，CSV 手填值优先，程序会向 stderr 输出 warning。基金买卖都会处理 `discount_amount` 和 `commission_amount`：普通数字优惠视为抵扣；`discount_amount = cb:0.10` 或 `cashback:0.10` 视为另行返现，不改变确认金额，会额外写入资金账户入账和优惠收入。`cb:` 语法只支持投资交易。

启用投资导出后，`review.csv` 中 `action=invest` 的行必须能通过 Commodity 文件中的 `name` 元数据或配置中的别名匹配到基金；未匹配时程序会报错。确实不需要导出的投资条目应在 review 中改成 `action=skip`。
