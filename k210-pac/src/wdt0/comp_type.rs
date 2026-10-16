#[doc = "Register `comp_type` reader"]
pub type R = crate::R<CompTypeSpec>;
#[doc = "Register `comp_type` writer"]
pub type W = crate::W<CompTypeSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Component Type Register\n\nYou can [`read`](crate::Reg::read) this register and get [`comp_type::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`comp_type::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct CompTypeSpec;
impl crate::RegisterSpec for CompTypeSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`comp_type::R`](R) reader structure"]
impl crate::Readable for CompTypeSpec {}
#[doc = "`write(|w| ..)` method takes [`comp_type::W`](W) writer structure"]
impl crate::Writable for CompTypeSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets comp_type to value 0"]
impl crate::Resettable for CompTypeSpec {}
