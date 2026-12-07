#[doc = "Register `rfl` reader"]
pub type R = crate::R<RflSpec>;
#[doc = "Register `rfl` writer"]
pub type W = crate::W<RflSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Receive FIFO Level\n\nYou can [`read`](crate::Reg::read) this register and get [`rfl::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`rfl::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct RflSpec;
impl crate::RegisterSpec for RflSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`rfl::R`](R) reader structure"]
impl crate::Readable for RflSpec {}
#[doc = "`write(|w| ..)` method takes [`rfl::W`](W) writer structure"]
impl crate::Writable for RflSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets rfl to value 0"]
impl crate::Resettable for RflSpec {}
