#[doc = "Register `aad_data` reader"]
pub type R = crate::R<AadDataSpec>;
#[doc = "Register `aad_data` writer"]
pub type W = crate::W<AadDataSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Additional authenticated data\n\nYou can [`read`](crate::Reg::read) this register and get [`aad_data::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`aad_data::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct AadDataSpec;
impl crate::RegisterSpec for AadDataSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`aad_data::R`](R) reader structure"]
impl crate::Readable for AadDataSpec {}
#[doc = "`write(|w| ..)` method takes [`aad_data::W`](W) writer structure"]
impl crate::Writable for AadDataSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets aad_data to value 0"]
impl crate::Resettable for AadDataSpec {}
