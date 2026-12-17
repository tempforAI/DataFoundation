# MES 接口说明

v2 接口用 Bearer 令牌(找 MES 管理员在后台生成,长期有效),请求头 Authorization: Bearer <令牌>。

生产工单:GET /mes/api/v2/work-orders。返回 data(工单数组)和 links.next(下一页的完整地址,直接请求它就行,
最后一页是 null)。limit 最大 100。工单里的 device 是设备编码,和设备管理系统的 deviceCode 对得上;
state:RELEASED 已下达、RUNNING 生产中、DONE 完工。start 是 UTC 时间。

老接口(还没迁到 v2 的)在 /mes/legacy 下面,用 HTTP Basic 认证,账号 mes_reader,密码问管理员。
目前只剩日产量报表:GET /mes/legacy/output-reports,返回数组,翻页靠响应头 Link 里 rel="next" 的地址,
page / per_page 两个参数也可以自己拼。
