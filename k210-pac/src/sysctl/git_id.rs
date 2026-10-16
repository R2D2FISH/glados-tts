#[doc = "Register `git_id` reader"]
pub type R = crate::R<GitIdSpec>;
#[doc = "Register `git_id` writer"]
pub type W = crate::W<GitIdSpec>;
impl core::fmt::Debug for R {
    fn fmt(&self, f: &mut core::fmt::Formatter) -> core::fmt::Result {
        write!(f, "{}", self.bits())
    }
}
impl W {}
#[doc = "Git short commit id\n\nYou can [`read`](crate::Reg::read) this register and get [`git_id::R`](R). You can [`reset`](crate::Reg::reset), [`write`](crate::Reg::write), [`write_with_zero`](crate::Reg::write_with_zero) this register using [`git_id::W`](W). You can also [`modify`](crate::Reg::modify) this register. See [API](https://docs.rs/svd2rust/#read--modify--write-api)."]
pub struct GitIdSpec;
impl crate::RegisterSpec for GitIdSpec {
    type Ux = u32;
}
#[doc = "`read()` method returns [`git_id::R`](R) reader structure"]
impl crate::Readable for GitIdSpec {}
#[doc = "`write(|w| ..)` method takes [`git_id::W`](W) writer structure"]
impl crate::Writable for GitIdSpec {
    type Safety = crate::Unsafe;
}
#[doc = "`reset()` method sets git_id to value 0"]
impl crate::Resettable for GitIdSpec {}
