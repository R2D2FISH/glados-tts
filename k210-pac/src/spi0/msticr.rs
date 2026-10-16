#[doc = "Register `msticr` reader"]
pub type R = crate::R<MsticrSpec>;
#[doc = "Register `msticr` writer"]
pub type W = crate::W<MsticrSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Multi-Master Interrupt Clear Register\n\nYou can [`read`](crate::Reg::read) this register and get [`msticr::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`msticr::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct MsticrSpec;
impl crate::RegisterSpec for MsticrSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`msticr::R`](R) reader structure"]
impl crate::Readable for MsticrSpec {}
#[doc = "`write(|w| ..)` method takes [`msticr::W`](W) writer structure"]
impl crate::Writable for MsticrSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets msticr to value 0"]
impl crate::Resettable for MsticrSpec {}
