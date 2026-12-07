#[doc = "Register `pc_num` reader"]
pub type R = crate::R<PcNumSpec>;
#[doc = "Register `pc_num` writer"]
pub type W = crate::W<PcNumSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Plaintext/ciphertext input data count in bytes, minus one\n\nYou can [`read`](crate::Reg::read) this register and get [`pc_num::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`pc_num::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct PcNumSpec;
impl crate::RegisterSpec for PcNumSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`pc_num::R`](R) reader structure"]
impl crate::Readable for PcNumSpec {}
#[doc = "`write(|w| ..)` method takes [`pc_num::W`](W) writer structure"]
impl crate::Writable for PcNumSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets pc_num to value 0"]
impl crate::Resettable for PcNumSpec {}
