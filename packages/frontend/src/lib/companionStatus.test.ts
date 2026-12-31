import { describe, expect, it } from "vitest";
import { describeDayPhase, MOOD_EMOJI, WEATHER_LABELS } from "@/components/map/mapConstants";
import { cleanCQCodes } from "./format";
import {
  describeEmotionAtmosphere,
  describeMood,
  describePhoneBattery,
  describeRelationCloseness,
  describeSatiety,
  describeScene,
  describeSocialEnergy,
  describeStamina,
  describeWeather,
} from "./companionStatus";

describe("companionStatus 自然状态语映射", () => {
  it("将体力/饱腹/社交能量/电量数值转译为无数值的自然状态语", () => {
    expect(describeStamina(90).label).toBe("神采奕奕");
    expect(describeStamina(60).label).toBe("精力不错");
    expect(describeStamina(35).label).toBe("略显疲惫");
    expect(describeStamina(15).label).toBe("有些犯困");

    expect(describeSatiety(85).label).toBe("刚吃饱很满足");
    expect(describeSatiety(55).label).toBe("刚刚好");
    expect(describeSatiety(30).label).toBe("有点小饿");
    expect(describeSatiety(10).label).toBe("肚子饿啦");

    expect(describeSocialEnergy(80).label).toBe("很想找人聊聊");
    expect(describeSocialEnergy(50).label).toBe("乐于轻松交流");
    expect(describeSocialEnergy(25).label).toBe("偏爱安静独处");
    expect(describeSocialEnergy(10).label).toBe("想先独自充会儿电");

    expect(describePhoneBattery(80).label).toBe("电量充足");
    expect(describePhoneBattery(40).label).toBe("电量正常");
    expect(describePhoneBattery(15).label).toBe("快要没电了");
  });

  it("将情绪、二维心境与关系强度转译为生活化中文", () => {
    expect(describeMood("calm")).toBe("平静舒缓");
    expect(describeMood("excited")).toBe("雀跃兴奋");
    expect(describeEmotionAtmosphere(0.6, 0.75)).toBe("兴致勃勃、眉眼带笑");
    expect(describeEmotionAtmosphere(-0.5, 0.25)).toBe("兴致不高、略显沉闷");
    expect(describeEmotionAtmosphere(null, 0.5)).toBeNull();
    expect(describeRelationCloseness("close_friend", 75)).toBe("很要好的朋友");
    expect(describeRelationCloseness(undefined, 90)).toBe("挚友");
    expect(describeWeather("sunny")).toBe("晴朗");
    expect(describeWeather("rainy")).toBe("细雨");
    expect(describeScene("home")).toBe("家");
    expect(describeScene("park")).toBe("公园");
    expect(describeScene("bookstore")).toBe("书店");
    expect(describeScene("school")).toBe("学校");
    expect(describeScene("shrine")).toBe("神社");
    expect(describeScene("forest")).toBe("森林");
    expect(describeScene("coast")).toBe("海岸");
    expect(describeScene("convenience_store")).toBe("便利店");
    expect(describeScene("shopping_street")).toBe("商业街");
    expect(describeScene("custom_spot")).toBe("custom_spot");
    expect(describeScene(null)).toBe("小镇某处");
    expect(WEATHER_LABELS.foggy?.label).toBe("薄雾");
    expect(MOOD_EMOJI.proud).toBeTruthy();
    expect(MOOD_EMOJI.anxious).toBeTruthy();
    expect(cleanCQCodes("[CQ:at,qq=123] 你好 [CQ:face,id=1]")).toBe("你好");
    expect(cleanCQCodes("")).toBe("");
    expect(describeDayPhase("evening")).toBe("傍晚黄昏");
  });
});
