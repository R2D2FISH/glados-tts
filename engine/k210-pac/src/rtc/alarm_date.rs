#[doc = "Register `alarm_date` reader"]
pub type R = crate::R<AlarmDateSpec>;
#[doc = "Register `alarm_date` writer"]
pub type W = crate::W<AlarmDateSpec>;
#[doc = "Field `week` reader - Week. Range \\[0,6\\]. 0 is Sunday."]
pub type WeekR = crate::FieldReader;
#[doc = "Field `week` writer - Week. Range \\[0,6\\]. 0 is Sunday."]
pub type WeekW<'a, REG> = crate::FieldWriter<'a, REG, 3>;
#[doc = "Field `day` reader - Day. Range \\[1,31\\] or \\[1,30\\] or \\[1,29\\] or \\[1,28\\]"]
pub type DayR = crate::FieldReader;
#[doc = "Field `day` writer - Day. Range \\[1,31\\] or \\[1,30\\] or \\[1,29\\] or \\[1,28\\]"]
pub type DayW<'a, REG> = crate::FieldWriter<'a, REG, 5>;
#[doc = "Field `month` reader - Month. Range \\[1,12\\]"]
pub type MonthR = crate::FieldReader;
#[doc = "Field `month` writer - Month. Range \\[1,12\\]"]
pub type MonthW<'a, REG> = crate::FieldWriter<'a, REG, 4>;
#[doc = "Field `year` reader - Year. Range \\[0,99\\]"]
pub type YearR = crate::FieldReader<u16>;
#[doc = "Field `year` writer - Year. Range \\[0,99\\]"]
pub type YearW<'a, REG> = crate::FieldWriter<'a, REG, 12, u16>;
impl R {
    #[doc = "Bits 0:2 - Week. Range \\[0,6\\]. 0 is Sunday."]
    #[inline(always)]
    pub fn week(&self) -> WeekR {
        WeekR::new((self.bits & 7) as u8)
    }
    #[doc = "Bits 8:12 - Day. Range \\[1,31\\] or \\[1,30\\] or \\[1,29\\] or \\[1,28\\]"]
    #[inline(always)]
    pub fn day(&self) -> DayR {
        DayR::new(((self.bits >> 8) & 0x1f) as u8)
    }
    #[doc = "Bits 16:19 - Month. Range \\[1,12\\]"]
    #[inline(always)]
    pub fn month(&self) -> MonthR {
        MonthR::new(((self.bits >> 16) & 0x0f) as u8)
    }
    #[doc = "Bits 20:31 - Year. Range \\[0,99\\]"]
    #[inline(always)]
    pub fn year(&self) -> YearR {
        YearR::new(((self.bits >> 20) & 0x0fff) as u16)
    }
}
impl W {
    #[doc = "Bits 0:2 - Week. Range \\[0,6\\]. 0 is Sunday."]
    #[inline(always)]
    pub fn week(&mut self) -> WeekW<'_, AlarmDateSpec> {
        WeekW::new(self, 0)
    }
    #[doc = "Bits 8:12 - Day. Range \\[1,31\\] or \\[1,30\\] or \\[1,29\\] or \\[1,28\\]"]
    #[inline(always)]
    pub fn day(&mut self) -> DayW<'_, AlarmDateSpec> {
        DayW::new(self, 8)
    }
    #[doc = "Bits 16:19 - Month. Range \\[1,12\\]"]
    #[inline(always)]
    pub fn month(&mut self) -> MonthW<'_, AlarmDateSpec> {
        MonthW::new(self, 16)
    }
    #[doc = "Bits 20:31 - Year. Range \\[0,99\\]"]
    #[inline(always)]
    pub fn year(&mut self) -> YearW<'_, AlarmDateSpec> {
        YearW::new(self, 20)
    }
}
#[doc = "Alarm date information\n\nYou can [`read`](crate::Reg::read) this register and get [`alarm_date::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`alarm_date::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct AlarmDateSpec;
impl crate::RegisterSpec for AlarmDateSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`alarm_date::R`](R) reader structure"]
impl crate::Readable for AlarmDateSpec {}
#[doc = "`write(|w| ..)` method takes [`alarm_date::W`](W) writer structure"]
impl crate::Writable for AlarmDateSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets alarm_date to value 0"]
impl crate::Resettable for AlarmDateSpec {}
