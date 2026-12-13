"""PCW V1Au: zero-based FC04 addresses, read-only; live and provisional points separated."""
import modbus

METRICS = [(17,'Lokal sıcaklık',10,'°C','Sensörler',True),
           (18,'Humitemp sıcaklığı',10,'°C','Sensörler',True),
           (19,'Dönüş nemi',10,'%','Sensörler',True),
           (28,'Aktif setpoint',10,'°C','Setpoint',True),
           (29,'Nem setpoint (ön eşleşme)',10,'%','Setpoint',True),
           (13,'Soğutma talebi (ön eşleşme)',1,'%','Çalışma',True)]

def poll(c):
    values=c.read(6,24,func=4)
    detail=[]; kpis=[]; alarms=[]; errors=[]
    def add(addr,label,text,group,kpi=False,alarm=False):
        row=dict(group=group,label=label,id=f'FC04 {addr}',text=text,alarm=alarm)
        detail.append(row)
        if kpi: kpis.append(row)
    for addr,label,scale,unit,group,kpi in METRICS:
        raw=values[addr-6]
        text='Kullanılamıyor' if raw==32768 else f'{modbus.as_signed(raw)/scale:g} {unit}'
        add(addr,label,text,group,kpi)
    state=values[1]
    add(7,'Ünite durumu (ön eşleşme)', 'Kapalı (kod 3)' if state==3 else f'Kod {state} — doğrulanmadı','Çalışma',True)
    general=values[0]
    add(6,'Genel alarm göstergesi (ön eşleşme)',str(general),'Alarm tanılama',True, general==1)
    if general==1: alarms.append(dict(name='Genel alarm göstergesi aktif (ön eşleşme)'))
    try:
        events=c.read(5000,16,func=4)
        for addr,raw in enumerate(events,5000):
            add(addr,'Olay maskesi (ön eşleşme)',f'0x{raw:04X}','Alarm tanılama')
            for bit in range(16):
                if raw & (1<<bit):
                    alarms.append(dict(name=f'Olası olay: FC04 {addr}, bit {bit} (isim doğrulanmadı)'))
    except (OSError,modbus.ModbusError,ValueError) as e:
        c.close(); errors.append(str(e))
    note='Sıcaklık/nem/setpoint canlı eşleşme. Durum, soğutma ve olay maskeleri ön eşleşme; aktif alarm ile doğrulanmadı. Fan, vana ve su sensörleri doğrulanmadı.'
    if errors: note+=' Kısmi okuma: '+ '; '.join(errors)
    return dict(profile='Vertiv PCW V1Au V4',kpis=kpis,detail=detail,alarms=alarms,alarm_known=False,note=note,info={'model':'PCW V1Au'})
