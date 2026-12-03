from apscheduler.schedulers.background import BackgroundScheduler
from PyQt5.QtCore import QObject, pyqtSignal, QThread
import time
from datetime import datetime, timedelta
import pandas as pd
import numpy as np
import pickle
import threading
from zoneinfo import ZoneInfo

# Measurement time (s) from the first injection: single injection / triple injection.
MEAS_TIME_S = {1: 1500, 3: 700}

# Peak-free regions (seconds) used for the straight-line baseline: 1-5 min and 23-25 min.
BASELINE_WINDOWS_S = ((60, 300), (1380, 1500))

# Uncomment line 76 when valve connected
class GPC_handler(QObject):
    GPC_complete = pyqtSignal(dict)
    # Standard initiation, also pass a PicoGPC object in, which gives access to the RI signal
    def __init__(self, parent, main, PicoGPC):
        super().__init__() 
        self.main = main
        self.iter = 0
        self.GPCResults = None
        uk_timezone = ZoneInfo("Europe/London")
        
        self.GPCscheduler = BackgroundScheduler(timezone=uk_timezone)
        self.event = threading.Event()
        self.RealTime = [datetime.now()] * 3
        self.PicoGPC = PicoGPC
        self.GPCValve = self._get_gpc_valve()
        self.PicoGPC.dataReady.connect(self.import_data)

    def _get_gpc_valve(self):
        """Return the configured valve used to inject GPC samples."""
        controller = self.main.controller

        # Keep compatibility with the original fixed five-valve layout, where
        # the outlet/sample valve was always valve5.
        gpc_valve = getattr(controller, "valve5", None)
        if gpc_valve is not None:
            return gpc_valve

        valves = getattr(controller, "valve_widgets", [])
        for valve in valves:
            name = valve.nameEdit.text().strip().lower()
            if name in {"outlet", "sample", "gpc"}:
                return valve

        if len(valves) == 1:
            return valves[0]

        raise RuntimeError(
            "No GPC sample valve is configured. Add an Outlet valve "
            "(or configure five valves so the outlet is valve5)."
        )

    # Start a thread for GPC - either for analysis (default) or for a calibration
    def GPC_start(self, type='default', injnum=1, sampleID=None, inj_interval_s=175, conditions=None):
        print("GPC start")
        if type == 'default':
            self.injnum = injnum
            self.inj_interval_s = inj_interval_s
            self.conditions = conditions or {}
            self.sampleID = sampleID
            GPC_Thread = threading.Thread(target=self.GPC_run)
            GPC_Thread.start()
        elif type == 'calibrant':
            calib_Thread = threading.Thread(target=self.calibrant_run)
            calib_Thread.start()

    # Initialise a calibrant run, and then return results via signal to GPC_calibration tab in GUI
    def calibrant_run(self):
        print("GPC calibrant triggered")
        self.GPC_calibrant_inject()
        self.event.wait()
        print("completed", datetime.now())
        calib_data  = self.GPCdata
        StartTime = self.InjectionTime
        print(StartTime)
        self.calibResults = self.calib_analysis(calib_data, StartTime)
        self.GPC_complete.emit(self.calibResults)
    # Initialise a triple injection GPC run, and then return results via signal to GPC_calibration tab in GUI
    def GPC_run(self):
        print("GPC triggered!")
        if self.injnum==3:
            self.iter = 0
            self.GPCscheduler.add_job(self.GPC_inject, trigger='interval', seconds=getattr(self, 'inj_interval_s', 175), id='GPC_inject')
            self.GPCscheduler.start()
        self.GPC_inject()
        self.event.wait()
        # Change to commented
        # Check if GPCdata exists and if so, use it
        if hasattr(self, 'GPCdata'): 
            GPCdata = self.GPCdata
        
            StartTime = [rt if isinstance(rt, datetime) else datetime.now() for rt in self.RealTime]
            print('RealTime', self.RealTime)
            self.GPCResults = self.GPC_analysis(GPCdata, StartTime)
            print("GPC completed! Results =")
            print(f"{self.GPCResults['Averages']}") 
            
            self.GPC_complete.emit(self.GPCResults)
        print("all done")

    # Calibrant Injection; start monitoring RI signal
    def GPC_calibrant_inject(self):
        # set measurement time in seconds
        meas_time = 900 # Adjust this to match the expected elution time of the calibrant, to ensure the whole chromatogram is captured
        # Print start and end times, and set them in GUI on appropriate QLabels
        print("Injection number", str(self.iter+1), "time=", datetime.now().strftime("%H:%M:%S"))
        self.main.GPC_calibration.start_time.setText(datetime.now().strftime("%H:%M:%S"))
        print("Expected end time =", (datetime.now() + timedelta(seconds=meas_time)).strftime("%H:%M:%S"))
        self.main.GPC_calibration.end_time.setText((datetime.now() + timedelta(seconds=meas_time)).strftime("%H:%M:%S"))
        self.InjectionTime = datetime.now()
        # Injection via valve object
        self.GPCValve.valveSample()
        print("self.Picomeasure")
        # Monitor RI signal for measurement time
        self.PicoGPC.measure(meas_time)
        # threading.Timer(3, self.delayed_return).start() #3s delay

    def GPC_inject(self):
        meas_time = MEAS_TIME_S[3] if self.injnum == 3 else MEAS_TIME_S[1]

        if self.iter == 0:
            self.main.GPC_runner.start_time.setText(datetime.now().strftime("%H:%M:%S"))
            self.main.GPC_runner.end_time.setText((datetime.now() + timedelta(seconds=meas_time)).strftime("%H:%M:%S"))
            # Each GPC sample is its own measurement: RI (ch1) and UV (ch2) read every ~0.2 s for meas_time.
            self.PicoGPC.measure(meas_time)
        print("Injection number", str(self.iter+1), "time=", datetime.now().strftime("%H:%M:%S"))
        # Sample valve each time inject runs
        
        ######CHANGE TO ACTUALLY SAMPLE VALVE#######
        
        self.GPCValve.valveSample()
        self.RealTime[self.iter] = datetime.now()
        self.iter +=1
        if self.iter >= 3:
            self.GPCscheduler.remove_job('GPC_inject')
            # Change this to the start time thing
            # threading.Timer(3, self.delayed_return).start() #3s delay

    def import_data(self, data):
        print("Importing data")
        ## Uncomment these when attached to TC08
        self.GPCdata = data
        print(self.GPCdata)
        self.event.set()
        # self.delayed_return(self)
    
    def delayed_return(self):
        print("Data collected")
        self.event.set()  # Unblocks the waiting function
    

    @staticmethod
    def _baseline_correct(time_s, signal):
        # Fit one straight line through the baseline windows and subtract it from the whole trace.
        # A window with no data (e.g. 23-25 min on a shorter triple-injection trace) is skipped;
        # with fewer than 2 baseline points the signal is returned uncorrected.
        mask = np.zeros(len(time_s), dtype=bool)
        for start_s, end_s in BASELINE_WINDOWS_S:
            mask |= (time_s >= start_s) & (time_s <= end_s)
        if mask.sum() < 2:
            print("Baseline windows contain no data: signal left uncorrected.")
            return signal.copy()
        coefficients = np.polyfit(time_s[mask], signal[mask], 1)
        return signal - np.polyval(coefficients, time_s)

    def GPC_analysis(self,GPCresults, StartTime):
        chromlength = 800
        
        # Define detection limit for Peak filtering
        detectlimit = 7
        injnum = self.injnum
        # Initialise Results dictionary and other storage arrays
        chrom = np.zeros((chromlength,6))
        polpeak = pd.DataFrame()

        Results = {"rawchrom": GPCresults,
                "Mn": np.zeros(injnum),
                "Mw": np.zeros(injnum),
                "PD": np.zeros(injnum),
                "MP": np.zeros(injnum),
                "chrom": [],
                "polpeak": [],
                "StartTime": StartTime,
                "Averages":[],
                "injnum": self.injnum,
                "sampleID": self.sampleID,
                "conditions": getattr(self, "conditions", {}),
                }

        # Load calibration polynomial. Without one (none exists yet) we still baseline-correct
        # and keep the chromatograms; Mn/Mw/PD/MP are left as NaN.
        try:
            with open(r'C:\Users\Pcubed\miniconda3\envs\P3\Calibration.pkl', 'rb') as f:
                poly = pickle.load(f)
        except (FileNotFoundError, OSError):
            poly = None
            print("No GPC calibration found: saving baseline-corrected chromatograms only.")

        #Convert GPC results to arrays (explicit copies so the raw data is not modified by the baseline subtraction)
        if "RI" in GPCresults.columns:
            elution_time = GPCresults["Time"].to_numpy(copy=True)
            RI_signal = GPCresults["RI"].to_numpy(copy=True)
            uv_signal = GPCresults["UV"].to_numpy(copy=True) if "UV" in GPCresults.columns else None # Check if UV data exists, and if so, convert to array, otherwise set to None
        else:
            elution_time, RI_signal = GPCresults.to_numpy(copy=True).T
            uv_signal = None
        #Add start time manipulation (see MATLAB)
        #Points on baseline (ADJUST after calibration)

        # Baseline: a straight line through the peak-free regions at 1-5 min and 23-25 min
        # (see BASELINE_WINDOWS_S), subtracted from RI and from UV.
        RI_signal = self._baseline_correct(elution_time, RI_signal)
        Results["RI_corrected"] = RI_signal.copy()
        if uv_signal is not None:
            uv_signal = self._baseline_correct(elution_time, uv_signal)
            Results["UV_corrected"] = uv_signal.copy()

        indices = []
        for rt in StartTime:
            # Find the closest index in the elution_time array for each StartTime
            rt_seconds = (rt - StartTime[0]).total_seconds()
            time_diffs = np.abs(elution_time - rt_seconds)
            closest_index = np.argmin(time_diffs)
            indices.append(closest_index)

        Results["injection_times"] = [rt.strftime("%Y-%m-%d %H:%M:%S") for rt in StartTime[:injnum]]

        for i in range(injnum):
            start_idx = indices[i]
            end_idx = start_idx + chromlength
            
            
            
            # Define region of interest (i.e. chromatogram) for analysis in each loop & filter
            elution_time_ana = elution_time[start_idx:end_idx]
            RI_signal_ana = RI_signal[start_idx:end_idx]
            # Make elution_time_ana start at 0
            elution_time_ana = elution_time_ana - elution_time_ana[0]

            if poly is None:
                # No calibration: keep the baseline-corrected chromatogram only.
                n_points = min(len(elution_time_ana), chromlength)
                chrom[:n_points, 2*i] = elution_time_ana[:n_points]
                chrom[:n_points, 2*i+1] = RI_signal_ana[:n_points]
                Results["Mn"][i] = Results["Mw"][i] = Results["PD"][i] = Results["MP"][i] = np.nan
                continue

            # Filter for data between min and max calibrant elution
            peakfilter = ((elution_time_ana > 122) & (elution_time_ana < 201))
            peakdata = RI_signal_ana[peakfilter]
            peaktime = elution_time_ana[peakfilter]

            # Check if peak exists - if not, set penalty values
            if max(peakdata) < 0.25:
                PD = 3
                MP = 0
                Mn = 0
                Mw = 0
                chrom[:,2*i] = elution_time_ana
                chrom[:,2*i+1] = RI_signal_ana
                # polpeak = 0
            else:
                # Normalise peak data
                peakdata = peakdata/max(peakdata)
                # Set detection limit relative to peak height and eliminate data below threshold
                peakfilter = peakdata > max(peakdata)/detectlimit
                peakdata = peakdata[peakfilter]
                peaktime = peaktime[peakfilter]
                # Convert time scale to MW using calibration polynomial
                M1 = poly[0]*peaktime**3
                M2 = poly[1]*peaktime**2
                M3 = poly[2]*peaktime
                M4 = poly[3]
                MWData = M1+M2+M3+M4
                MWData = 10**MWData
            
                # Calculate number average molecular weight
                Mn = sum(peakdata*MWData)/sum(peakdata)
                Mw = sum(peakdata*MWData**2)/sum(peakdata*MWData)
                PD = Mw/Mn
                # Find location of peak maximum 
                MP = MWData[np.argmax(peakdata)]
                # Store chromatogram data
                chrom[:,2*i] = elution_time_ana
                chrom[:,(2*i)+ 1] = RI_signal_ana
                # Store polynomial peak data
                newpolpeak = pd.DataFrame([MWData,peakdata]).T
                polpeak = pd.concat([polpeak,newpolpeak],axis=1).fillna(0)
            # Store results in Results dict:
            Results["Mn"][i] = Mn
            Results["Mw"][i] = Mw
            Results["PD"][i] = PD
            Results["MP"][i] = MP
            
        Results["chrom"] = pd.DataFrame(chrom)
        if uv_signal is not None:
            Results["rawchrom"] = pd.DataFrame(GPCresults, columns=["Time", "RI", "UV"])
        else:
            Results["rawchrom"] = pd.DataFrame(GPCresults, columns=["Time", "Signal"])
        Results["polpeak"] = polpeak
        Results["Averages"] = pd.DataFrame([[np.mean(Results["Mn"]), np.mean(Results["Mw"]), np.mean(Results["PD"]), np.mean(Results["MP"])]], columns=["Mn", "Mw", "PD", "MP"])

        return Results



    



    def calib_analysis(self, calib_data, StartTime):
        chromlength = 800
        # Initialise Results dictionary and other storage arrays
        chrom = np.zeros((chromlength,2))
        Results = {"rawchrom": calib_data,
                "chrom": [],
                "StartTime": StartTime,
                "max_elution_time":[],
                }


        #Convert GPC results to two separate arrays
        if "RI" in calib_data.columns:
            elution_time = calib_data["Time"].to_numpy()
            RI_signal = calib_data["RI"].to_numpy()
        else:
            elution_time, RI_signal = calib_data.to_numpy().T
        elution_time = elution_time[0:chromlength]
        RI_signal = RI_signal[0:chromlength]
        #Add start time manipulation (see MATLAB)
        #Points on baseline (ADJUST after calibration)
        fitpoints = (
            (elution_time > 0) & (elution_time < 80) |
            (elution_time > 300) # not this was 320 before i changed JG - check it 
        )
        # fitpoints = (
        #             (elution_time > 0) & (elution_time < 2) |
        #             (elution_time > 10)
        #         )

        # Fit polynomial to baseline
        baseline = np.polyfit(elution_time[fitpoints], RI_signal[fitpoints], 1)
        # Subtract baseline
        RI_signal -= np.polyval(baseline, elution_time)
        # Find location of peak max for calibrant elution time
        max_index = np.argmax(RI_signal)
        # Get the elution time of the maximum peak
        Results["max_elution_time"] = elution_time[max_index]
        # Store chrom
        chrom[:,0] = elution_time
        chrom[:,1] = RI_signal
        Results["chrom"] = chrom

        return Results
