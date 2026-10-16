#[doc = "Register `current_value` reader"]
pub type R = crate::R<CurrentValueSpec>;
#[doc = "Register `current_value` writer"]
pub type W = crate::W<CurrentValueSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Current Value Register\n\nYou can [`read`](crate::Reg::read) this register and get [`current_value::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`current_value::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct CurrentValueSpec;
impl crate::RegisterSpec for CurrentValueSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`current_value::R`](R) reader structure"]
impl crate::Readable for CurrentValueSpec {}
#[doc = "`write(|w| ..)` method takes [`current_value::W`](W) writer structure"]
impl crate::Writable for CurrentValueSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets current_value to value 0"]
impl crate::Resettable for CurrentValueSpec {}
