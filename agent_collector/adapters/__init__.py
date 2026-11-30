from .csdn import CSDN
from .github import GitHub
from .juejin import Juejin
from .linuxdo import LinuxDo
from .v2ex import V2EX

ADAPTERS = {
    "github": GitHub,
    "linux_do": LinuxDo,
    "v2ex": V2EX,
    "juejin": Juejin,
    "csdn": CSDN,
}
