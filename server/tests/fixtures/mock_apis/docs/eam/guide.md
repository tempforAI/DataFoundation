# 设备管理系统 接口对接说明(给集成商)

联系设备部信息化组申请接入,开通后会拿到一个 key,调用时放在请求头 X-EAM-Key 里。key 不要写进前端页面。

## 设备台账

`GET /api/v1/devices`,按页取,页号参数 pageNo 从 1 开始,每页条数 pageSize 最大 100,不传默认 20。
返回最外层是 code / msg / data,code 等于 0 才算成功;其他值的含义看 msg(比如 key 不对会给 401001)。
data.records 是这一页的设备,data.total 是总台数,data.pages 是总页数。可以加 status 过滤:1 在用、2 停用、3 报废。

字段说明:deviceCode 就是设备编码,跟维修工单里的编码是一个东西;lineName 是产线(一号线、二号线、三号线);
workshop 是车间;commissionDate 是投用日期(只到日)。

单台设备:`GET /api/v1/devices/{设备编码}`,查不到不会返回 404,而是 code = 404001。

## 故障代码

`GET /api/v1/fault-codes`,一次全给,不分页,数据量很小。

## 其他

接口限流每秒 10 次左右,超了会慢,不会报错。时间都是北京时间。
