# 成对补录派单

导演在一份当前正式剪辑上为甲、乙各登记两个备选窗。候选的坐标采用原剪辑版的零基半开区间，每帧都须有对白片段。当前版上的资格取决于那些原对白帧是否仍在、是否连续、是否保持原顺序。完整移动原片段可以保留资格。即使原位置及样值都相同，复制件也不能补足缺失的原对白帧。

两席应有一组彼此不相交的原窗可兑现。普通剪辑按整批完成后的布局判断。有解时正常发布，无解时返回 409，版头与成对派单的可领结果维持原状。首领固定原窗和补录号。该窗在签发前必须保持合格，签发后可以剪去。已签原窗仍占用本组对应的原版区间，直到两席签齐。两席签齐后可以用新组号另办一组，原组仍可查询和复领。

## HTTP 请求

沿用 README 中的 JSON 约定。`pair_id` 和剪辑版号是正整数。席位固定为 `A`（甲）和 `B`（乙）。每席的 `candidates` 字典项以候选号为键，同席有两个不同的非空字符串键。相同候选号可以出现在不同席位。值为 `[start,end]` 数组。

| 请求 | JSON 字段 | 成功响应 |
| --- | --- | --- |
| `POST /recording-pairs` | `pair_id`、`revision_id`、`candidates` | 201，组视图 |
| `GET /recording-pairs/{id}` | 路径里的 `pair_id` | 200，组视图 |
| `POST /recording-pairs/{id}/claim` | `seat`、`candidate_id`、`revision_id` | 201，`{"take_id": 补录号}` |

组视图包含 `pair_id`、`revision_id`、`policy` 和 `seats`。顶层 `revision_id` 是查询所见的当前正式版。`seats` 的 `A` 和 `B` 各含 `offered` 和 `claim`。`offered` 是该席当下可首领的候选号数组。`claim` 在尚未领取时为 `null`，已经领取时给出成功请求的 `candidate_id`、`revision_id` 及生成的 `take_id`，该席 `offered` 为空数组。

全服务使用一种 `policy`。`plan` 每版展示一组可行安排，每个未领席只可领其中分给自己的一项。同一版上既有安排仍可领取，换版可以为未领取席另行安排。`choice` 显示每个未领席所有仍有完整配对的候选。即使没有新版，一席首领也会让另一席的某些候选失格。请求落在仍可首领的范围内才可办成。

创建时以 `revision_id` 对应场景的当前正式版为原版。过期版、重复组号、该场已有未签齐组或两席无可行配对均返回 409。首领提交查询所见的版号。首次领取的版号过期、候选已不可领或已成领取改参均返回 409。已成领取按组号、席位及原 `candidate_id`、原 `revision_id` 复领同一 `take_id`，包括换版、签发和重开之后。非法请求返回 400，未知组号或创建时的未知原版返回 404。错误使用原有 `error`、`message` 格式。

领取所得普通补录单的 `revision_id`、`start`、`end` 指向候选登记时的原版及原窗。演员用原 `POST /takes/return` 交回整窗，导演用原 `POST /takes/apply` 各自签发。定稿的 `revision_id` 仍为实际用于混音的正式版，`take` 保留原窗、实际覆盖和实收偏移。普通单继续使用原有规则。

## 删去乙的独有窗

向 `POST /assets` 登记 `{"source":"pair-example","sample_rate":48000,"frames":[10,20,30]}`。在场景 `pair-example` 开首版，对同一素材用三条 `insert` 分别将素材区间 `[0,1)`、`[1,2)`、`[2,3)` 放在 `dialogue` 的第 0、1、2 帧，每条产生独立出现。下例用首版号 1。实际请求取 `/edits` 返回的版号。

```json
{
  "pair_id": 7,
  "revision_id": 1,
  "candidates": {"A": {"U": [0, 1], "V": [1, 2]}, "B": {"U": [0, 1], "W": [2, 3]}}
}
```

取得建组响应后，在首次领取前提交以下剪辑。

```json
{
  "scene": "pair-example",
  "parent_revision_id": 1,
  "instructions": [{"op": "remove", "track": "dialogue", "start": 2, "end": 3}]
}
```

这次剪辑应发布。假定返回版号 2，`GET /recording-pairs/7` 在 `A.offered` 中只有 `V`，在 `B.offered` 中只有 `U`。两次 `POST /recording-pairs/7/claim` 分别提交 `{"seat":"A","candidate_id":"V","revision_id":2}` 和 `{"seat":"B","candidate_id":"U","revision_id":2}`。甲交回 `[71]`，乙交回 `[82]`，分别签发。从两个定稿号读到的声音依次为 `[10,71]` 和 `[82,20]`，原窗依次为 `[1,2)` 和 `[0,1)`，派发版均为 1。

另开同样的场景，在未首领时一次移除 `[1,3)`，只剩公共窗 U。此时发布返回 409，查版头仍是初版。若只移除 W 并用同素材的新出现替换 V，结果同样无解。只移除 W 后把原 V 完整移到空位，则甲仍能领取 V，定稿列出原窗和移位后的实际覆盖。

`python3 -B -m examples.recording_pair_probe` 用普通补录接口的请求处理器复演三种派法，输出实际声音、原窗或未签状态。项目现有 `.pointwise-runtime.json` 登记了完整回归和工作日演示，启动方式见 README。
