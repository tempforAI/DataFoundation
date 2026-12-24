# 进销存开放平台对接手册(节选)

## 1 鉴权

平台给每个对接方分配 appKey 和 appSecret。先调用

    GET /open/auth/token?appKey=xxx&appSecret=yyy

成功返回 {"code": 0, "data": {"accessToken": "...", "expire": 7200}},expire 单位是秒。之后所有接口都在请求头里带
X-Access-Token: <accessToken>(注意没有 Bearer 前缀)。令牌过期或被平台回收时接口返回 HTTP 401、code 40100,重新换一个即可。

## 2 备件

/open/v2/parts:用 offset + limit 翻页,limit 最大 200。返回 rows 和 totalCount。备件号 part_no 的前缀是类别代码。

## 3 出入库流水

/open/v2/stock-moves:流水量大,用游标翻页。第一次不传 cursor,之后把上一页返回的 nextCursor 原样带上;nextCursor 为空字符串说明已经到底。
size 控制每页条数(默认 100)。做增量同步时可以带 since(ISO 时间,带时区),只返回 moved_at 不早于它的流水。
direction:IN 入库,OUT 出库。

## 4 供应商

/open/v2/suppliers 直接返回数组,没有分页。
