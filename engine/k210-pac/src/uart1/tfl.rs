#[doc = "Register `tfl` reader"]
pub type R = crate::R<TflSpec>;
#[doc = "Register `tfl` writer"]
pub type W = crate::W<TflSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Transmit FIFO Level\n\nYou can [`read`](crate::Reg::read) this register and get [`tfl::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`tfl::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct TflSpec;
impl crate::RegisterSpec for TflSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`tfl::R`](R) reader structure"]
impl crate::Readable for TflSpec {}
#[doc = "`write(|w| ..)` method takes [`tfl::W`](W) writer structure"]
impl crate::Writable for TflSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets tfl to value 0"]
impl crate::Resettable for TflSpec {}
