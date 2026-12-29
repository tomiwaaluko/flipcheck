import json
from policyengine_us import Simulation
Y='2025'; M='2025-06'
def one(flag=False, ssi=0.0, receives=False, state='CA'):
    person={
      'ssi':{M:ssi},
      'receives_ssi':{M:receives},
      'medicaid_ltss_has_section_1619b_ssi_status':{M:flag},
      'age':{Y:45.0},
    }
    sit={'people':{'p1':person},'households':{'household':{'members':['p1'],'state_code':{Y:state}}}}
    for plural,sing in [('spm_units','spm_unit'),('families','family'),('tax_units','tax_unit'),('marital_units','marital_unit')]:
        sit[plural]={sing:{'members':['p1']}}
    sim=Simulation(situation=sit)
    def calc(v,p=Y):
        x=sim.calculate(v,p)
        try:
            if hasattr(x,'decode_to_str'): x=x.decode_to_str()
            return x.tolist()[0]
        except Exception:
            return str(x)
    return {
      'input_1619b_month':calc('medicaid_ltss_has_section_1619b_ssi_status',M),
      'classification':calc('medicaid_ssi_recipient_state_classification'),
      'output':calc('is_ssi_recipient_for_medicaid'),
    }
for state in ['CA']:
  for flag,ssi,receives in [(False,0,False),(True,0,False),(False,1,False),(False,0,True),(True,0,True)]:
    print(state,flag,ssi,receives,json.dumps(one(flag,ssi,receives,state),sort_keys=True,default=str))
